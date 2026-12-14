import os
import json
import importlib
import logging.config

import click
from flask import Blueprint, redirect, url_for

from app import app, base_path, configure_app, setup_logging, setup_security, setup_mail
from app.database import db
from app.utils.security_headers import init_security_headers

from app import filters
from app.api.v1.endpoints import register_namespaces as api_register_namespaces
from app.api.restx import api
from app import runner


def initialize_api(flask_app):
    # -- Restx -- #
    blueprint = Blueprint('api', __name__, url_prefix='/api')
    api.init_app(blueprint)
    api_register_namespaces()
    flask_app.register_blueprint(blueprint)


def initialize_app(flask_app):
    db.init_app(flask_app)

    setup_security(flask_app)
    setup_mail(flask_app)

    init_security_headers(flask_app)

    flask_app.register_blueprint(filters.mod)

    initialize_api(flask_app)

    # -- Load Modules --#
    from app.modules.backoffice import mod as backoffice_bp
    from app.modules.map import mod as map_bp
    from app.modules.file.controllers import mod as file_bp

    # -- Register blueprint(s) --#
    flask_app.register_blueprint(backoffice_bp)
    flask_app.register_blueprint(map_bp)
    flask_app.register_blueprint(file_bp)

    from app.modules.print import jobs as print_jobs
    print_jobs.register()

    from app.database.schema import create_schema, create_runner_tables, ensure_fs_uniquifier, ensure_print_outputs, \
        ensure_unique_rows, ensure_record_history, ensure_shared_layers, ensure_viewer_mail_roles

    # -- Create database schema
    with app.app_context():
        log = logging.getLogger(__name__)
        try:
            created = create_schema()
            if created:
                log.info('Database schema created!')
            create_runner_tables()
            ensure_fs_uniquifier()
            ensure_print_outputs()
            ensure_viewer_mail_roles()
            ensure_unique_rows()
            ensure_record_history()
            ensure_shared_layers()
        except Exception as e:
            log.error('Database Initialization error: {}'.format(str(e)))
            raise


def load_plugins():
    """
        This code looks for any modules or packages in the given directory, loads them
        and then registers a blueprint - blueprints must be created with the name 'module'
        Implemented directory scan
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'plugins')
    if (os.path.basename(os.path.dirname(os.path.abspath(__file__)))).lower() == 'scalargis':
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'app', 'plugins')

    dir_list = os.listdir(path)

    mods = {}

    if 'SCALARGIS_PLUGINS' in app.config.keys():
        plugins = app.config['SCALARGIS_PLUGINS']
        dir_list.clear()
        for plugin in plugins:
            dir_list.append(plugin)

    for fname in dir_list:
        if os.path.isdir(os.path.join(path, fname)) and os.path.exists(os.path.join(path, fname, '__init__.py')):
            mods[fname] = importlib.import_module('.' + fname, 'app.plugins')
            if hasattr(mods[fname], 'module_api'):
                module = getattr(mods[fname], 'module_api')
                app.register_blueprint(module)
            if hasattr(mods[fname], 'module'):
                module = getattr(mods[fname], 'module')
                app.register_blueprint(module)
        elif os.path.isfile(os.path.join(path, fname)):
            '''
            Deprecated: will be removed in next main version, use folder plugin instead
            '''
            name, ext = os.path.splitext(fname)
            if ext == '.py' and not name == '__init__':
                mods[name] = importlib.import_module('.' + name, 'app.plugins2')
                module = getattr(mods[name], 'module')
                app.register_blueprint(module)


def load_extensions():
    """
        This code looks for any modules or packages in the given directory, loads them
        and then registers a blueprint - blueprints must be created with the name 'module'
        Implemented directory scan
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'extensions')
    if (os.path.basename(os.path.dirname(os.path.abspath(__file__)))).lower() == 'scalargis':
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'app', 'extensions')

    dir_list = os.listdir(path)

    mods = {}

    if 'SCALARGIS_EXTENSIONS' in app.config.keys():
        extensions = app.config['SCALARGIS_EXTENSIONS']
        dir_list.clear()
        for extension in extensions:
            dir_list.append(extension)

    for fname in dir_list:
        if os.path.isdir(os.path.join(path, fname)) and os.path.exists(os.path.join(path, fname, '__init__.py')):
            mods[fname] = importlib.import_module('.' + fname, 'app.extensions')
            if hasattr(mods[fname], 'module_api'):
                module = getattr(mods[fname], 'module_api')
                app.register_blueprint(module)
            if hasattr(mods[fname], 'module'):
                module = getattr(mods[fname], 'module')
                app.register_blueprint(module)


def run(argv):
    log = logging.getLogger(__name__)
    if os.path.basename(os.getcwd()).lower() == 'app':
        os.chdir(os.path.join(os.getcwd(), '../'))

    try:
        runner.check_role(app, runner.ENTRY_SERVER)
        initialize_app(app)
        load_plugins()
        load_extensions()

        reloader = '--reloader' in argv
        threaded = '--threaded' in argv

        runner.init_app(app, start_runner=not reloader or os.environ.get('WERKZEUG_RUN_MAIN') == 'true')

        port = int(os.environ.get('PORT')) if os.environ.get('PORT') else 5000

        app.run(host="0.0.0.0", port=port, use_reloader=reloader, threaded=threaded)
    except Exception as e:
        log.error('Could not initialize ScalarGIS. Status: {}'.format(e))
        raise


def init_wsgi(start_runner=True, entry=runner.ENTRY_SERVER):
    runner.check_role(app, entry)
    initialize_app(app)
    load_plugins()
    load_extensions()
    runner.init_app(app, start_runner=start_runner)

@app.route("/")
def home():
    logger = logging.getLogger(__name__)
    logger.debug('Main page request')

    if 'DEFAULT_APP_PAGE' in app.config and app.config['DEFAULT_APP_PAGE']:
        action = app.config['DEFAULT_APP_PAGE'].lower()

        if '.' in action:
            return redirect(url_for(action), 302)
        elif '/' in action:
            return redirect(action, 302)
        else:
            return redirect(url_for('map.index'), 302)
    else:
        from app.modules.map.controllers import index
        return index(path=None)


@app.route("/check_path")
def check_path():
    return '<div>' + base_path + '</div><div>' + os.path.abspath(__file__) + '</div>'


@app.cli.command()
def init_db():
    db.init_app(app)
    setup_security(app)

    from app.database.schema import create_schema
    create_schema()

    print('Successful Database Initialization!')


@app.cli.command()
def load_sample_data():
    configure_app(app)

    db.init_app(app)
    setup_security(app)

    from app.database.schema import load_sample_data
    load_sample_data()

    print('Sample data successfully loaded!')


@app.cli.command('convert-shared-layers')
@click.option('--dry-run', 'dry_run', is_flag=True, help='Show the plan and write nothing (the default).')
@click.option('--apply', 'apply', is_flag=True, help='Make the library layers and the pointers.')
@click.option('--min-viewers', type=click.IntRange(min=1), default=2, show_default=True,
              help='The number of viewers a layer copy must be in.')
@click.option('--viewer', 'viewer_ids', type=int, multiple=True, help='Limit the run to this viewer id.')
@click.option('--report', 'report_path', type=click.Path(dir_okay=False),
              help='Write the JSON report and a text summary.')
@click.option('--revert', 'revert_path', type=click.Path(exists=True, dir_okay=False),
              help='Put back the viewers of this apply report.')
def convert_shared_layers(dry_run, apply, min_viewers, viewer_ids, report_path, revert_path):
    """Turns the layer copies that repeat across viewers into shared layer pointers."""
    if sum(1 for flag in (dry_run, apply, bool(revert_path)) if flag) > 1:
        raise click.UsageError('Use one of --dry-run, --apply, --revert.')
    if apply and not report_path:
        raise click.UsageError('--apply needs --report, because --revert reads it.')

    db.init_app(app)
    setup_security(app)
    initialize_api(app)

    from app.database.schema import ensure_record_history, ensure_shared_layers
    from app.api.v1.portal.dao import shared_layer
    ensure_record_history()
    ensure_shared_layers()

    if revert_path:
        with open(revert_path, encoding='utf-8') as f:
            report = json.load(f)
        if report.get('command') != 'convert-shared-layers' or report.get('mode') != 'apply':
            raise click.UsageError('The file is not the report of an apply.')
        result = shared_layer.revert_conversion(report)
        for key, value in result.items():
            print('%s: %d %s' % (key, len(value), value))
        if result['changed_since_apply'] or result['missing']:
            raise SystemExit(1)
        return

    if apply:
        report = shared_layer.apply_conversion(min_viewers, viewer_ids, report_path)
    else:
        report = shared_layer.plan_conversion(min_viewers, viewer_ids)
        if report_path:
            shared_layer.write_report(report, report_path)
    print(shared_layer.conversion_summary(report), end='')
    if report.get('differences'):
        print('Rolled back: a served config changed.')
        raise SystemExit(1)
