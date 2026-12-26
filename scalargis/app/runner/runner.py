"""Background runner: queued jobs and periodic tasks, woken through PostgreSQL LISTEN/NOTIFY."""
import json
import logging
import os
import select
import shutil
import signal
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from sqlalchemy import and_, or_, text

from app.database import db
from app.utils import utc_now
from app.models.runner import (Job, RunnerHeartbeat, FINISHED_STATUSES,
                               STATUS_DONE, STATUS_FAILED, STATUS_QUEUED, STATUS_RUNNING, STATUS_WAITING)

logger = logging.getLogger(__name__)

JOB_CHANNEL = 'scalargis_jobs'
LEADER_LOCK_KEY = 7286337500
MODE_EXTERNAL = 'external'
LISTEN_POLL_SECONDS = 60
LISTEN_RETRY_MAX_SECONDS = 30
RUNNER_KEY_PREFIX = 'runner:'
PERIODIC_KEY_PREFIX = 'periodic:'
LOCAL_QUEUE_PREFIX = 'local-'
TRUE_VALUES = ('1', 'true', 'yes', 'on')
WAITING_MAX_SECONDS = 86400

_job_types = {}
_private_types = set()
_periodics = {}
_job_event = threading.Event()
_wake_lock = threading.Lock()
_wakes = {}
_wake_events = {}
_runner = None
_runner_lock = threading.Lock()
_config = {}
_current_job = threading.local()


def _env_int(name, default):
    """Integer env var, or default when unset or empty."""
    value = os.environ.get(name)
    return int(value) if value else default


def max_run_seconds():
    """RUNNER_JOB_MAX_RUN_SECONDS: the reaper fails a running job after this time."""
    return _env_int('RUNNER_JOB_MAX_RUN_SECONDS', 600)


def job_seconds_left():
    """Seconds until the run limit of the job of this thread, or the full limit when the thread runs no job."""
    started = getattr(_current_job, 'started', None)
    return max_run_seconds() - (time.monotonic() - started if started is not None else 0)


def max_wait_seconds():
    """RUNNER_JOB_MAX_WAIT_SECONDS: the reaper fails a queued job this long after its creation."""
    return _env_int('RUNNER_JOB_MAX_WAIT_SECONDS', 600)


def runner_mode():
    """RUNNER_MODE: 'external' keeps the runner out of the web process."""
    return (os.environ.get('RUNNER_MODE') or '').strip().lower()


def configure(app):
    """Read RUNNER_QUEUE and RUNNER_PERIODIC from the Flask config. The env var wins over the config key."""
    _config.clear()
    for name in ('RUNNER_QUEUE', 'RUNNER_PERIODIC'):
        if name in app.config:
            _config[name] = app.config[name]


def _setting(name):
    """(declared, value) of a runner setting, from the env var or else the Flask config."""
    if name in os.environ:
        return True, os.environ[name]
    if name in _config:
        return True, _config[name]
    return False, None


def local_mode():
    """True when no RUNNER_QUEUE is declared: the runner of a developer machine."""
    return not _setting('RUNNER_QUEUE')[0]


def runner_queue():
    """RUNNER_QUEUE: the queue of this app line. With no RUNNER_QUEUE declared it is local-<hostname>."""
    declared, value = _setting('RUNNER_QUEUE')
    if not declared:
        return LOCAL_QUEUE_PREFIX + socket.gethostname()
    return str(value if value is not None else '').strip()


ENTRY_SERVER = 'server'
ENTRY_GUNICORN = 'gunicorn'
ENTRY_WORKER = 'worker'
ENTRY_SERVICES = 'services'


class RoleError(RuntimeError):
    """The runner settings of a process do not fit its entry point."""


def in_container():
    """True inside a Docker container."""
    return os.path.exists('/.dockerenv')


def role(entry):
    """The runner role of a process from its entry point and settings. Raises RoleError for a role that orphans jobs."""
    external = runner_mode() == MODE_EXTERNAL
    declared = not local_mode()
    if entry == ENTRY_GUNICORN and not external:
        raise RoleError('gunicorn needs RUNNER_MODE=external and a worker service, because each gunicorn process '
                        'would start a runner of its own')
    if entry == ENTRY_WORKER:
        if not declared and (external or in_container()):
            raise RoleError('the worker declares no RUNNER_QUEUE, so it would take only the jobs of its own host. '
                            'Declare RUNNER_QUEUE, empty for the main line')
        return 'worker' if declared else 'local worker'
    if external and not declared:
        raise RoleError('RUNNER_MODE=external with no RUNNER_QUEUE declared queues jobs that no worker takes. '
                        'Declare RUNNER_QUEUE, empty for the main line')
    if entry == ENTRY_SERVICES:
        return 'services'
    if external:
        return 'web'
    return 'web with runner' if declared else 'local web with runner'


def periodic_enabled():
    """RUNNER_PERIODIC: run the periodic tasks and take the leader lock. When it is empty, on unless in local mode."""
    declared, value = _setting('RUNNER_PERIODIC')
    text_value = str(value if value is not None else '').strip().lower()
    if not declared or not text_value:
        return not local_mode()
    return text_value in TRUE_VALUES


def stored_type(name):
    """The job type as the job table stores it: queue/name when RUNNER_QUEUE is set."""
    queue = runner_queue()
    return '{0}/{1}'.format(queue, name) if queue else name


def plain_type(stored):
    """The registered name of a stored job type of this queue."""
    queue = runner_queue()
    prefix = queue + '/' if queue else ''
    return stored[len(prefix):] if prefix and stored.startswith(prefix) else stored


_process_ids = {}


def host_id():
    """Host, pid and a random part of this process, for the heartbeat rows and the job owner."""
    pid = os.getpid()
    if pid not in _process_ids:
        _process_ids[pid] = '{0}/pid{1}/{2}'.format(socket.gethostname(), pid, uuid.uuid4().hex[:8])
    return _process_ids[pid]


class Periodic(object):
    """A task that the leader runner calls every interval seconds and on each wake."""

    def __init__(self, name, fn, interval):
        self.name = name
        self.fn = fn
        self.interval = interval

    def seconds(self):
        """The interval in seconds. A callable interval is read at each run."""
        value = self.interval() if callable(self.interval) else self.interval
        return max(float(value), 1.0)


class JobContext(object):
    """What a job handler gets: the job fields and a folder for its result files."""

    def __init__(self, job):
        self.id = job.id
        self.type = plain_type(job.type)
        self.payload = job.payload or {}
        self.created_by = job.created_by
        self.result_path = None

    def work_dir(self):
        """Folder for this job's files. The cleanup deletes it with the job."""
        path = os.path.join(job_files_root(), str(self.id))
        os.makedirs(path, exist_ok=True)
        return path

    def remember(self, key, value):
        """Store key in the job payload with its own commit, so a rerun of the job reads it."""
        self.payload = dict(self.payload, **{key: value})
        Job.query.filter(Job.id == self.id).update({'payload': self.payload}, synchronize_session=False)
        db.session.commit()


def job_files_root():
    """Root folder of the job files, inside the shared tmp volume."""
    from instance import settings
    return os.path.join(settings.APP_TMP_DIR, 'jobs')


class RetryLater(Exception):
    """A handler raises it to run its job again after delay seconds, with a new payload."""

    def __init__(self, delay, payload, reason):
        super(RetryLater, self).__init__(reason)
        self.delay = delay
        self.payload = payload


def register_job_type(name, fn, private=False):
    """Register fn(ctx) as the handler of the job type name. A private job loses its payload when it finishes."""
    _job_types[name] = fn
    if private:
        _private_types.add(name)


def _finished_values(stored, values):
    """The values of a job that finishes, with an empty payload when its type is private."""
    if stored.rsplit('/', 1)[-1] in _private_types:
        return dict(values, payload={})
    return values


def _back_status(next_try_at):
    """The status of a claimed job that goes back to the queue."""
    return STATUS_QUEUED if next_try_at is None else STATUS_WAITING


def register_periodic(name, fn, interval):
    """Register fn(wakes) to run in the leader runner every interval seconds and on wake(name)."""
    _periodics[name] = Periodic(name, fn, interval)
    _wake_event(name)


def job_types():
    """Names of the registered job types."""
    return sorted(_job_types)


def periodic_key(name):
    """Heartbeat key of a periodic task."""
    return PERIODIC_KEY_PREFIX + name


def _wake_event(name):
    with _wake_lock:
        if name not in _wake_events:
            _wake_events[name] = threading.Event()
        return _wake_events[name]


def queue_local_wake(name, payload=None):
    """Queue a wake for the periodic task name in this process."""
    with _wake_lock:
        _wakes.setdefault(name, []).append(payload)
        event = _wake_events.get(name)
    if event is not None:
        event.set()


def pop_wakes(name):
    """Take the queued wake payloads of the periodic task name."""
    with _wake_lock:
        return _wakes.pop(name, [])


def _pg_engine():
    """The bound engine when it is PostgreSQL, else None."""
    try:
        bind = db.session.get_bind()
    except Exception:
        return None
    if getattr(getattr(bind, 'dialect', None), 'name', None) != 'postgresql':
        return None
    return getattr(bind, 'engine', bind)


def _notify(message):
    """Send message on JOB_CHANNEL. True when PostgreSQL took it."""
    engine = _pg_engine()
    if engine is None:
        return False
    try:
        with engine.begin() as conn:
            conn.execute(text('SELECT pg_notify(:c, :p)'), {'c': JOB_CHANNEL, 'p': json.dumps(message)})
        return True
    except Exception as notify_err:
        logger.warning('runner: NOTIFY failed: %s', notify_err)
        return False


def enqueue(name, payload=None, created_by=None):
    """Queue a job of the type name, commit the session and wake the runners. Returns the job id."""
    if name not in _job_types:
        raise ValueError('unknown job type: {0}'.format(name))
    job = Job(id=uuid.uuid4(), type=stored_type(name), payload=payload or {}, status=STATUS_QUEUED, attempts=0,
              created_by=created_by, created_at=utc_now())
    db.session.add(job)
    db.session.commit()
    if not _notify({'job': str(job.id)}):
        _job_event.set()
    return job.id


def takes_jobs():
    """True when a runner takes the jobs of this process: its own runner, or the worker of a web."""
    return _runner is not None or (runner_mode() == MODE_EXTERNAL and not local_mode())


def enqueue_apart(name, payload):
    """Queue a waiting job in a transaction of its own, which leaves the session of the caller as it is."""
    if name not in _job_types:
        raise ValueError('unknown job type: {0}'.format(name))
    job_id, now = uuid.uuid4(), utc_now()
    bind = db.session.get_bind()
    with getattr(bind, 'engine', bind).begin() as conn:
        conn.execute(Job.__table__.insert().values(id=job_id, type=stored_type(name), payload=payload,
                                                   status=STATUS_WAITING, attempts=0, created_at=now, next_try_at=now))
    if not _notify({'job': str(job_id)}):
        _job_event.set()
    return job_id


def wake(name, payload=None):
    """Wake the periodic task name in the leader runner. payload is a short string or None."""
    if _notify({'wake': name, 'p': payload}):
        return True
    queue_local_wake(name, payload)
    return False


def handle_message(payload):
    """Turn one NOTIFY payload into a job wake or a periodic wake."""
    try:
        message = json.loads(payload or '')
    except ValueError:
        return
    if not isinstance(message, dict):
        return
    if 'job' in message:
        _job_event.set()
    elif 'wake' in message and periodic_enabled():
        queue_local_wake(message['wake'], message.get('p'))


def _write_beat(key, host, error=None, start=False):
    """Write a heartbeat row in its own transaction. Never raises. True on success."""
    try:
        now = utc_now()
        row = db.session.get(RunnerHeartbeat, key)
        if row is None:
            row = RunnerHeartbeat(key=key, beat_count=0, started_at=now)
            db.session.add(row)
        row.host = host
        row.updated_at = now
        if start:
            row.started_at = now
            row.last_beat_at = None
            row.last_error = None
        elif error is not None:
            row.last_error = error
        else:
            row.last_beat_at = now
            row.beat_count = (row.beat_count or 0) + 1
            row.last_error = None
        db.session.commit()
        return True
    except Exception as beat_err:
        db.session.rollback()
        logger.warning('runner: heartbeat %s failed: %s', key, beat_err)
        return False


def touch_beat_file():
    """Touch the file named by RUNNER_BEAT_FILE, for a container health check. Never raises."""
    path = os.environ.get('RUNNER_BEAT_FILE')
    if not path:
        return
    try:
        with open(path, 'a'):
            pass
        os.utime(path, None)
    except OSError as touch_err:
        logger.warning('runner: beat file %s failed: %s', path, touch_err)


def run_periodic(name, wakes=(), beat=True, host=None):
    """Run the periodic task name once in the current context and write its heartbeat. True on success."""
    periodic = _periodics[name]
    try:
        periodic.fn(list(wakes))
    except Exception as run_err:
        db.session.rollback()
        logger.exception('runner: periodic %s failed', name)
        if beat:
            _write_beat(periodic_key(name), host or host_id(), error=str(run_err)[:2000] or 'error')
        return False
    if beat:
        _write_beat(periodic_key(name), host or host_id())
    return True


def transition(job_id, from_status, to_status, owner, attempts, values=None):
    """Move a job from from_status to to_status when its status, runner and attempts still match. True when it moved."""
    changes = dict(values or {})
    changes['status'] = to_status
    moved = (Job.query
             .filter(Job.id == job_id, Job.status == from_status, Job.attempts == attempts,
                     Job.runner.is_(None) if owner is None else Job.runner == owner)
             .update(changes, synchronize_session=False)) == 1
    if not moved:
        logger.warning('runner: job %s not moved from %s to %s, its status, runner or attempts changed',
                       job_id, from_status, to_status)
    return moved


def claim_job(host):
    """Mark the next due job of a known type as running for host, jobs with no send time first. (id, attempts) or None."""
    types = [stored_type(name) for name in _job_types]
    if not types:
        return None
    try:
        due = and_(Job.status == STATUS_WAITING, Job.next_try_at <= utc_now())
        job = (Job.query
               .filter(or_(Job.status == STATUS_QUEUED, due), Job.type.in_(types))
               .order_by(Job.next_try_at.isnot(None), Job.created_at)
               .with_for_update(skip_locked=True)
               .limit(1)
               .first())
        if job is None:
            db.session.rollback()
            return None
        job_id, attempts = job.id, job.attempts
        if not transition(job_id, job.status, STATUS_RUNNING, job.runner, attempts,
                          {'started_at': utc_now(), 'attempts': attempts + 1, 'runner': host, 'error': None}):
            db.session.rollback()
            return None
        db.session.commit()
        return job_id, attempts + 1
    except Exception as claim_err:
        db.session.rollback()
        logger.warning('runner: job claim failed: %s', claim_err)
        return None


def run_job(job_id, owner=None, attempts=None):
    """Run one claimed job and store its result or its error. Returns the stored status, or None."""
    job = db.session.get(Job, job_id)
    if job is None:
        return None
    if owner is None:
        owner, attempts = job.runner, job.attempts
    ctx = JobContext(job)
    job_type = ctx.type
    fn = _job_types.get(job_type)
    result, status, error = None, STATUS_DONE, None
    _current_job.started = time.monotonic()
    try:
        if fn is None:
            raise LookupError('no handler for job type {0}'.format(job_type))
        result = fn(ctx)
    except RetryLater as later:
        db.session.rollback()
        return _retry(job_id, owner, attempts, later)
    except Exception as job_err:
        db.session.rollback()
        logger.exception('runner: job %s (%s) failed', job_id, job_type)
        result, status, error = None, STATUS_FAILED, str(job_err)[:2000] or job_err.__class__.__name__
    finally:
        _current_job.started = None
    try:
        moved = _finish(job_id, owner, attempts, status, result, ctx.result_path, error, job_type)
    except Exception as save_err:
        db.session.rollback()
        logger.exception('runner: job %s result not saved', job_id)
        status = STATUS_FAILED
        moved = _finish(job_id, owner, attempts, status, None, None,
                        'result not saved: {0}'.format(save_err)[:2000], job_type)
    return status if moved else None


def _retry(job_id, owner, attempts, later):
    """Make a running job wait for its next try, and give back the attempt of its claim."""
    values = {'attempts': attempts - 1, 'runner': None, 'started_at': None, 'error': str(later)[:2000],
              'payload': later.payload, 'next_try_at': utc_now() + timedelta(seconds=later.delay)}
    for _ in range(2):
        try:
            moved = transition(job_id, STATUS_RUNNING, STATUS_WAITING, owner, attempts, values)
            db.session.commit()
            return STATUS_WAITING if moved else None
        except Exception as save_err:
            db.session.rollback()
            logger.error('runner: job %s retry not saved: %s', job_id, save_err.__class__.__name__)
    return None


def _finish(job_id, owner, attempts, status, result, result_path, error, job_type):
    values = {'result': result, 'result_path': result_path, 'error': error, 'finished_at': utc_now()}
    moved = transition(job_id, STATUS_RUNNING, status, owner, attempts, _finished_values(job_type, values))
    db.session.commit()
    return moved


def reap_lost_jobs(wakes=None):
    """Requeue or fail the running jobs of a stopped runner, and fail the jobs past their run, wait, or age limit."""
    now = utc_now()
    stale_before = now - timedelta(seconds=max(6 * _env_int('RUNNER_POLL_SECONDS', 10), 60))
    live = {row.key[len(RUNNER_KEY_PREFIX):] for row in RunnerHeartbeat.query.filter(
        RunnerHeartbeat.key.like(RUNNER_KEY_PREFIX + '%'), RunnerHeartbeat.last_beat_at >= stale_before)}
    max_attempts = _env_int('RUNNER_JOB_MAX_ATTEMPTS', 2)
    max_run, max_wait = max_run_seconds(), max_wait_seconds()
    run_before = now - timedelta(seconds=max_run)
    running = [(job.id, job.runner, job.attempts, job.started_at, job.type, job.next_try_at) for job in
               Job.query.filter(Job.status == STATUS_RUNNING).with_for_update(skip_locked=True).all()]
    late = []
    for status, seconds, error in ((STATUS_QUEUED, max_wait, 'no runner took the job in {0} s'),
                                   (STATUS_WAITING, WAITING_MAX_SECONDS, 'the job did not finish in {0} s')):
        rows = (db.session.query(Job.id, Job.attempts, Job.type)
                .filter(Job.status == status, Job.created_at < now - timedelta(seconds=seconds))
                .with_for_update(skip_locked=True).all())
        late += [(job_id, attempts, job_type, status, error.format(seconds)) for job_id, attempts, job_type in rows]
    requeued = 0
    for job_id, owner, attempts, started_at, job_type, next_try_at in running:
        if owner not in live and attempts < max_attempts:
            to_status, values = _back_status(next_try_at), {'runner': None, 'started_at': None}
        elif owner not in live:
            to_status, values = STATUS_FAILED, {'error': 'the runner stopped during the job', 'finished_at': now}
        elif started_at is not None and started_at < run_before:
            to_status, values = STATUS_FAILED, {'error': 'the job ran longer than {0} s'.format(max_run),
                                                'finished_at': now}
        else:
            continue
        if to_status == STATUS_FAILED:
            values = _finished_values(job_type, values)
        if transition(job_id, STATUS_RUNNING, to_status, owner, attempts, values):
            requeued += to_status != STATUS_FAILED
            logger.warning('runner: job %s of %s, now %s: %s', job_id, owner, to_status,
                           values.get('error', 'requeued'))
    for job_id, attempts, job_type, status, error in late:
        values = _finished_values(job_type, {'error': error, 'finished_at': now})
        if transition(job_id, status, STATUS_FAILED, None, attempts, values):
            logger.warning('runner: job %s, now %s: %s', job_id, STATUS_FAILED, error)
    db.session.commit()
    if requeued and not _notify({'job': 'requeued'}):
        _job_event.set()
    return requeued


def cleanup_jobs(wakes=None):
    """Delete finished jobs and their files after the retention time, and old runner rows."""
    now = utc_now()
    cutoff = now - timedelta(hours=_env_int('RUNNER_JOB_RETENTION_HOURS', 24))
    root = job_files_root()
    removed = 0
    for job in Job.query.filter(Job.status.in_(FINISHED_STATUSES), Job.finished_at < cutoff).limit(500).all():
        shutil.rmtree(os.path.join(root, str(job.id)), ignore_errors=True)
        db.session.delete(job)
        removed += 1
    RunnerHeartbeat.query.filter(
        RunnerHeartbeat.key.like(RUNNER_KEY_PREFIX + '%'),
        RunnerHeartbeat.updated_at < now - timedelta(days=1),
    ).delete(synchronize_session=False)
    db.session.commit()
    return removed


register_periodic('runner.reap', reap_lost_jobs, 60)
register_periodic('runner.cleanup', cleanup_jobs, 3600)


class _Leader(object):
    """The session advisory lock that picks the one runner that runs the periodic tasks."""

    def __init__(self, app):
        self.app = app
        self.conn = None
        self.is_leader = False
        self.lock = threading.Lock()

    def hold(self):
        """True when this process holds the leader lock. Tries to take it when it is free."""
        with self.lock:
            with self.app.app_context():
                engine = _pg_engine()
            if engine is None:
                return True
            try:
                if self.conn is None:
                    proxied = engine.raw_connection()
                    proxied.detach()
                    self.conn = proxied.dbapi_connection
                    self.conn.autocommit = True
                    self.is_leader = False
                with self.conn.cursor() as cur:
                    if self.is_leader:
                        cur.execute('SELECT 1')
                    else:
                        cur.execute('SELECT pg_try_advisory_lock(%s)', (LEADER_LOCK_KEY,))
                        self.is_leader = bool(cur.fetchone()[0])
                        if self.is_leader:
                            logger.info('runner: %s holds the leader lock', host_id())
                return self.is_leader
            except Exception as lock_err:
                logger.warning('runner: leader connection lost: %s', lock_err)
                self.release()
                return False

    def release(self):
        """Close the lock connection, which frees the lock."""
        conn, self.conn, self.is_leader = self.conn, None, False
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class Runner(object):
    """Threads of one runner: the listener, the job dispatcher and one loop per periodic task."""

    def __init__(self, app):
        self.app = app
        configure(app)
        self.host = host_id()
        self.threads = max(_env_int('RUNNER_THREADS', 2), 1)
        self.poll = max(_env_int('RUNNER_POLL_SECONDS', 10), 1)
        self.stop_event = threading.Event()
        self.leader = _Leader(app)
        self.free = threading.Semaphore(self.threads)
        self.pool = ThreadPoolExecutor(self.threads, thread_name_prefix='runner-job')
        self.started_periodics = set()
        self.last_runner_beat = 0.0
        self.running = {}
        self.reported_hung = set()
        self.exit_on_hung = False

    def start(self):
        """Write the start heartbeat and start the threads."""
        with self.app.app_context():
            if _write_beat(RUNNER_KEY_PREFIX + self.host, self.host, start=True):
                touch_beat_file()
        self._thread('runner-listen', self._listen_loop)
        self._thread('runner-dispatch', self._dispatch_loop)
        periodics = sorted(_periodics) if periodic_enabled() else []
        for name in periodics:
            self._thread('runner-' + name, self._periodic_loop, _periodics[name])
        logger.info('runner: started on %s, %s job threads, job types %s, queue %s, periodic tasks %s',
                    self.host, self.threads, job_types(), runner_queue() or '-', periodics or '-')
        if local_mode():
            logger.warning('runner: local mode. No RUNNER_QUEUE is declared, so this runner takes only the jobs of '
                           'queue %s%s.',
                           runner_queue(), '' if periodics else ' and runs no periodic tasks')
        return self

    def stop(self, wait=False):
        """Stop the loops. Running jobs finish when wait is True."""
        self.stop_event.set()
        _job_event.set()
        with _wake_lock:
            events = list(_wake_events.values())
        for event in events:
            event.set()
        self.pool.shutdown(wait=wait)
        self.leader.release()

    def _thread(self, name, target, *args):
        thread = threading.Thread(target=target, args=args, name=name, daemon=True)
        thread.start()
        return thread

    def _listen_loop(self):
        delay = 1
        while not self.stop_event.is_set():
            dbapi_conn = None
            try:
                with self.app.app_context():
                    engine = _pg_engine()
                if engine is None:
                    logger.info('runner: no PostgreSQL engine, wakes stay in the process')
                    return
                proxied = engine.raw_connection()
                proxied.detach()
                dbapi_conn = proxied.dbapi_connection
                dbapi_conn.autocommit = True
                with dbapi_conn.cursor() as cur:
                    cur.execute('LISTEN ' + JOB_CHANNEL)
                logger.info('runner: listening on %s (%s)', JOB_CHANNEL, self.host)
                delay = 1
                _job_event.set()
                while not self.stop_event.is_set():
                    ready, _, _ = select.select([dbapi_conn], [], [], LISTEN_POLL_SECONDS)
                    if not ready:
                        with dbapi_conn.cursor() as cur:
                            cur.execute('SELECT 1')
                    dbapi_conn.poll()
                    while dbapi_conn.notifies:
                        handle_message(dbapi_conn.notifies.pop(0).payload)
            except Exception as listen_err:
                logger.warning('runner: LISTEN %s lost (%s), retry in %ss', JOB_CHANNEL, listen_err, delay)
            finally:
                if dbapi_conn is not None:
                    try:
                        dbapi_conn.close()
                    except Exception:
                        pass
            self.stop_event.wait(delay)
            delay = min(delay * 2, LISTEN_RETRY_MAX_SECONDS)

    def _dispatch_loop(self):
        _job_event.set()
        while not self.stop_event.is_set():
            _job_event.wait(self.poll)
            _job_event.clear()
            if self.stop_event.is_set():
                break
            self._beat_runner()
            self._check_hung()
            while not self.stop_event.is_set() and self.free.acquire(blocking=False):
                with self.app.app_context():
                    claimed = claim_job(self.host)
                if claimed is None:
                    self.free.release()
                    break
                if not self.stop_event.is_set():
                    try:
                        self.pool.submit(self._run_job, *claimed)
                        continue
                    except RuntimeError:
                        pass
                self._put_back(*claimed)
                self.free.release()
                break

    def _put_back(self, job_id, attempts):
        """Queue a claimed job again, with its attempt count before the claim."""
        with self.app.app_context():
            next_try_at = db.session.query(Job.next_try_at).filter(Job.id == job_id).scalar()
            if transition(job_id, STATUS_RUNNING, _back_status(next_try_at), self.host, attempts,
                          {'attempts': attempts - 1, 'runner': None, 'started_at': None}):
                db.session.commit()
                logger.info('runner: job %s queued again, the runner stopped', job_id)
            else:
                db.session.rollback()

    def _check_hung(self):
        """Log a job thread past 2 x RUNNER_JOB_MAX_RUN_SECONDS. A worker process then exits, and its restart frees it."""
        limit = 2 * max_run_seconds()
        now = time.monotonic()
        hung = [job_id for job_id, started in list(self.running.items())
                if now - started > limit and job_id not in self.reported_hung]
        if not hung:
            return
        self.reported_hung.update(hung)
        logger.error('runner: job %s ran past %s s and holds its thread', ', '.join(str(j) for j in hung), limit)
        if self.exit_on_hung:
            logger.error('runner: %s exits, so that its restart frees the job threads', self.host)
            logging.shutdown()
            os._exit(1)

    def _beat_runner(self):
        now = time.monotonic()
        if now - self.last_runner_beat < self.poll:
            return
        self.last_runner_beat = now
        with self.app.app_context():
            if _write_beat(RUNNER_KEY_PREFIX + self.host, self.host):
                touch_beat_file()

    def _run_job(self, job_id, attempts):
        self.running[job_id] = time.monotonic()
        try:
            with self.app.test_request_context('/'):
                run_job(job_id, self.host, attempts)
        except Exception:
            logger.exception('runner: job %s crashed', job_id)
        finally:
            self.running.pop(job_id, None)
            self.reported_hung.discard(job_id)
            self.free.release()
            _job_event.set()

    def _periodic_loop(self, periodic):
        event = _wake_event(periodic.name)
        next_due = time.monotonic()
        while not self.stop_event.is_set():
            event.wait(max(0.0, next_due - time.monotonic()))
            event.clear()
            if self.stop_event.is_set():
                break
            wakes = pop_wakes(periodic.name)
            due = time.monotonic() >= next_due
            if due:
                with self.app.app_context():
                    next_due = time.monotonic() + periodic.seconds()
            if not (wakes or due) or not self.leader.hold():
                continue
            try:
                with self.app.test_request_context('/'):
                    if periodic.name not in self.started_periodics:
                        self.started_periodics.add(periodic.name)
                        _write_beat(periodic_key(periodic.name), self.host, start=True)
                    if wakes:
                        run_periodic(periodic.name, wakes, beat=False, host=self.host)
                    if due:
                        run_periodic(periodic.name, (), beat=True, host=self.host)
            except Exception:
                logger.exception('runner: periodic loop %s failed', periodic.name)


def start_in_process(app):
    """Start the one runner of this process as threads. Returns it."""
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = Runner(app).start()
        return _runner


def run_forever(app):
    """Run the runner in the foreground until SIGTERM or SIGINT."""
    runner = start_in_process(app)
    runner.exit_on_hung = True
    stopping = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.set())
    while not stopping.wait(1):
        pass
    logger.info('runner: stopping')
    runner.stop(wait=False)
