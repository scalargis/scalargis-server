import logging
import os
import json
import re
import base64
import uuid
from app.utils import utc_now, iso_utc, local_today

from flask import request, current_app, url_for, render_template, render_template_string
from flask_security import current_user
from sqlalchemy import func, literal_column
from sqlalchemy.dialects.postgresql import insert as pg_insert
from flask_restx import marshal
from shapely.wkt import loads

from app.utils import geo
from app.utils import constants
from app.utils.constants import ROLE_ANONYMOUS
from app.utils.settings import get_site_settings, get_config_value
from app.utils.security import get_roles_names, get_user_roles, is_admin_or_manager, can_see_all_stats
from app.utils.mailing import send_mail
from app.utils.http import get_host_url, get_script_root, get_base_url, http_session
from app.utils import auditoria
from app.utils.files import bare_filename, contained_path, notifications_folder
from instance import settings
from ..serializers import generic_api_model, viewer_api_model
from ..serializers.print import print_api_model, print_group_api_model
from app.models.portal import *
from app.models.security import Role
from ...endpoints import get_user
from . import get_record_by_id
from .shared_layer import merge_shared_layers, unmerge_shared_layers
from.notification import get_new_notifications


logger = logging.getLogger(__name__)


def get_site_config():
    data = None
    status = 200

    record = SiteSettings.query.filter(SiteSettings.code.ilike('SITE_CONFIG')).one_or_none()
    if record:
        try:
            data = json.loads(record.setting_value)
            return data, status
        except:
            pass

    return None, status


def first_viewer(query, label, value):
    """Returns the viewer with the lowest id of a query, with a warning log when more than one matches."""
    records = query.order_by(Viewer.id).limit(2).all()
    if len(records) > 1:
        logger.warning('More than one viewer matches %s %r, using id %s', label, value, records[0].id)
    return records[0] if records else None


def get_viewer_record(viewer_id_or_slug):
    record = None

    if viewer_id_or_slug and viewer_id_or_slug.isdigit():
        #By Id
        record = get_record_by_id(Viewer, int(viewer_id_or_slug))
    elif isinstance(viewer_id_or_slug, str):
        value = viewer_id_or_slug.lower()
        #By slug
        record = first_viewer(Viewer.query.filter(func.lower(Viewer.slug) == value), 'slug', value)
        if not record:
            #By UUID
            record = first_viewer(Viewer.query.filter(func.lower(Viewer.uuid) == value), 'uuid', value)
        if not record:
            #By Name
            record = first_viewer(Viewer.query.filter(func.lower(Viewer.name) == value), 'name', value)

    return record


def get_app_default_viewer():
    user = get_user(request)

    record = None
    viewer_cfg = None
    status = 200

    if user and user.default_viewer:
        record = first_viewer(Viewer.query.filter(func.lower(Viewer.name) == user.default_viewer.lower()),
                              'name', user.default_viewer)
        if record and viewer_hidden(record, user):
            record = None
    if not record:
        record = first_viewer(Viewer.query.filter(Viewer.is_portal == True, Viewer.is_active.isnot(False)),
                              'is_portal', True)
    if not record:
        return {}, 404

    has_permission = False
    viewer_roles = []
    user_roles = []

    has_permission, status, viewer_roles, user_roles = check_viewer_permissions(record, user)

    if not has_permission:
        return {}, status

    viewer_cfg = build_viewer_config(record, user_roles, user)

    auditoria.log_viewer_async(current_app._get_current_object(), record.id, None,
                               auditoria.EnumAuditOperation.VisualizarMapa, None, None, user.id if user else None)

    return viewer_cfg, status

def get_app_viewer(viewer_id_or_slug, session=False):
    user = get_user(request)

    record = None
    viewer_cfg = None
    status = 200

    user_session = session
    if 'session' in request.args:
        user_session=True

    record = get_viewer_record(viewer_id_or_slug)
    if not record:
        return {}, 404

    #Check if viewer is active. Only owner has access to an inactive owner
    if record.is_active == False and (not user or record.owner_id != user.id):
        return {}, 404

    has_permission = False
    viewer_roles = []
    user_roles = []

    has_permission, status, viewer_roles, user_roles = check_viewer_permissions(record, user)

    if not has_permission:
        return {}, status

    viewer_cfg = build_viewer_config(record, user_roles, user, user_session)

    auditoria.log_viewer_async(current_app._get_current_object(), record.id, None,
                               auditoria.EnumAuditOperation.VisualizarMapa, None, None, user.id if user else None)

    return viewer_cfg, status


def save_viewer_session(viewer_id_or_slug, data):
    status = 200

    response = {
        "id": None, "viewer_uuid": None, "success": False
    }

    viewer = get_viewer_record(viewer_id_or_slug)
    if not viewer:
        return response, 404

    user = get_user(request)
    if not user or not user.is_authenticated or not user.is_active:
        return response, 401

    date_session = utc_now()
    config_json = json.loads(data['config_json']) if isinstance(data['config_json'], str) else data['config_json']
    config_json = unmerge_shared_layers(config_json)
    session_layers = data.get("session_layers", [])
    session_layers = json.loads(session_layers) if isinstance(session_layers, str) else session_layers
    session_data = json.dumps({"session_layers": session_layers, "config_json": config_json})

    table = UserViewerSession.__table__
    statement = pg_insert(table).values(viewer_id=viewer.id, user_id=user.id, config_json=session_data,
                                        created_at=date_session, id_user_create=user.id)
    statement = statement.on_conflict_do_update(
        index_elements=[table.c.viewer_id, table.c.user_id],
        set_={'config_json': session_data, 'updated_at': date_session, 'id_user_update': user.id},
    ).returning(table.c.id, literal_column('xmax = 0'))
    session_id, inserted = db.session.execute(statement).one()
    db.session.commit()
    status = 201 if inserted else 200

    response = {
            "id": session_id,
            "viewer_uuid": viewer.uuid,
            "session": {"id": session_id, "date": iso_utc(date_session)},
            "success": True
        }

    return response, status


def send_viewer_contact_message(viewer_id, data):
    status = 200

    response = {
        "id": None, "viewer_uuid": None, "success": False
    }

    viewer = get_viewer_record(viewer_id)
    user = get_user(request)
    if not viewer or viewer_hidden(viewer, user):
        return response, 404

    user_id = None
    if user and user.is_authenticated and user.is_active:
        user_id = user.id

    # CAPTCHA validation
    if user_id is None and get_config_value('CAPTCHA_SECRET_KEY'):
        captcha_url = 'https://www.google.com/recaptcha/api/siteverify'
        captcha_url = get_config_value('CAPTCHA_URL') if get_config_value('CAPTCHA_URL') else captcha_url
        pdata = {
            'secret': get_config_value('CAPTCHA_SECRET_KEY'),
            'response': data.get('captcha')
            }
        captcha_error_response = {
            "success": False,
            "message": 'Envio da mensagem não autorizado'
        }
        presp = http_session().post(captcha_url, data=pdata)
        if presp.status_code == 200:
            if presp.json()['success'] is not True:
                return captcha_error_response, 403
        else:
            return captcha_error_response, 403

    names = set()
    for f in data.get('files') or []:
        name = bare_filename(f.get('filename'))
        if name is None:
            return {"success": False, "message": 'Nome de ficheiro inválido'}, 400
        if name in names:
            return {"success": False, "message": 'Nome de ficheiro repetido'}, 400
        names.add(name)
        f['filename'] = name

    attachments = []
    pending_files = []

    message_uuid = str(uuid.uuid4().hex)

    record = ContactMessage()

    record.viewer_id = viewer_id
    if user and user.is_authenticated:
        record.name = user.name or user.username or user.email
        record.email = user.email
    else:
        record.name =  data['name'] if 'name' in data else None
        record.email = data['email'] if 'email' in data else None
    record.message = data.get('description') or data.get('message')

    record.message_json = json.dumps(data, indent = 4)

    record.user_id = user_id
    record.message_date = local_today()
    record.message_uuid = message_uuid

    #------ Files -------------------------------
    if 'files' in data:
        folder_path = notifications_folder()

        if folder_path:
            folder_path = os.path.join(folder_path, message_uuid)
            for f in data.get('files'):
                original_filename = f.get('filename')

                # Reference: https://www.codestudyblog.com/sfb2002b1/0225213558.html
                file_dict = re.match("data:(?P<type>.*?);(?P<encoding>.*?),(?P<data>.*)",
                                     f.get('data')).groupdict()

                filepath = contained_path(folder_path, original_filename)

                pending_files.append((filepath, base64.b64decode(file_dict['data'])))

                attachments.append({ "filename": original_filename, "filepath": filepath})
    #------ End Files ---------------------------

    db.session.add(record)

    db.session.commit()

    if pending_files:
        os.makedirs(os.path.dirname(pending_files[0][0]), exist_ok=True)
    for filepath, content in pending_files:
        with open(filepath, 'wb') as output:
            output.write(content)

    html = 'Mensagem submetida com sucesso. Obrigado pela sua participação.'

    send_email_notification(viewer_id=viewer_id, notification_id=record.id, notification_uuid=record.message_uuid,
                            author_name=record.name, author_email=record.email,
                            message_text=record.message, message_date=record.message_date,
                            attachments=attachments)

    auditoria.log_viewer(viewer_id, None, auditoria.EnumAuditOperation.ContactoMensagem, None, None, user_id)

    response = {
        "success": True,
        "message": html
        }

    return response, status


def get_app_viewer_print_group_details(viewer_id, group_id):
    user = get_user(request)

    status = 200

    viewer = db.session.query(Viewer).filter(Viewer.id == viewer_id).one_or_none()
    if viewer is None or viewer_hidden(viewer, user):
        return {}, 404

    has_permission, status, viewer_roles, user_roles = check_viewer_permissions(viewer, user)
    if not has_permission:
        return {}, status

    group = db.session.query(PrintGroup).filter(PrintGroup.id == group_id).one_or_none()
    if group is None:
        return {}, 404

    if constants.ROLE_ADMIN not in user_roles and not viewer_reaches_group(viewer, group.id):
        mode = print_check_mode()
        if mode != 'off':
            logger.warning('Print group request refused (viewer does not reach the group): viewer {0}, group {1}, '
                           'user {2}, mode {3}'.format(viewer.id, group.id, user.id if user else None, mode))
        if mode == 'enforce':
            return {}, 404

    group_cfg = {}
    group_uuid = uuid.uuid4()

    geom_filter = None
    geom_proj = None

    if 'geom_filter' in request.json:
        geoms = request.json['geom_filter']
        geoms_out = []
        if len(geoms)>0:
            for gm in geoms:
                gm = loads(gm)
                if group.tolerance_filter is not None and group.tolerance_filter != 0:
                    gm = gm.buffer(group.tolerance_filter)
                geoms_out.append(gm.wkt)
            geom_filter = geo.getGeometryFromWKT(geoms_out)

    if geom_filter:
        geom_proj = 'epsg:{0}'.format(request.json['geom_srid'])

    group_cfg = filter_print_group(viewer, group, geom_filter, geom_proj, user_roles, group.show_all_prints or False)

    if not group_cfg:
        return {}, 404

    #-- Layouts --#
    groups_layouts = []
    for l in group.layouts:
        groups_layouts.append({'id': l.id, 'format': l.format, 'orientation': l.orientation})

    prints_layouts = []
    fill_layouts_from_print_group(group, prints_layouts)

    group_cfg['layouts'] = { 'group': groups_layouts, 'prints': prints_layouts }
    # -- End Layouts --#

    return group_cfg, status

#-----------------------------------------------------------------------


def check_viewer_permissions(viewer, user):
    has_permission = True
    status = 200

    viewer_roles = get_roles_names(viewer.roles, False)
    user_roles = get_user_roles(user)

    if len(viewer_roles) > 0 and constants.ROLE_ADMIN not in user_roles and \
                    len(set(user_roles).intersection(viewer_roles)) == 0:
        has_permission = False
        if user and user.is_authenticated:
            status = 403
        else:
            status = 401

    if user and user.is_authenticated and viewer.owner_id == user.id:
        user_roles.append(constants.ROLE_OWNER)
        has_permission = True
        status = 200

    return has_permission, status, viewer_roles, user_roles


PRINT_GENERATE_CHECK = 'PRINT_GENERATE_CHECK'
PRINT_NOT_CONFIGURED = "A planta solicitada não está configurada."


def print_check_mode():
    """The PRINT_GENERATE_CHECK mode: enforce (the default), log, or off."""
    mode = str(get_config_value(PRINT_GENERATE_CHECK) or 'enforce').strip().lower()
    return mode if mode in ('log', 'off') else 'enforce'


def is_active_flag(value):
    """True unless the flag is False. NULL counts as active."""
    return value is not False


def viewer_hidden(viewer, user):
    """True when the viewer is inactive and the caller is not its owner."""
    return viewer.is_active is False and not (user and user.is_authenticated and viewer.owner_id == user.id)


def roles_allow(role_names, user_roles):
    """True when role_names is empty, the caller is admin, or the caller has one of the roles."""
    return len(role_names) == 0 or constants.ROLE_ADMIN in user_roles or \
        len(set(user_roles).intersection(role_names)) > 0


def viewer_print_group_paths(viewer):
    """Yields (group, role lists of the group chain) for each active print group that the viewer reaches."""
    stack = [(assoc.print_group, []) for assoc in viewer.print_group_assoc]
    seen = set()
    while stack:
        group, chain = stack.pop()
        if group is None or group.id in seen or not is_active_flag(group.is_active):
            continue
        seen.add(group.id)
        chain = chain + [get_roles_names(group.roles, False)]
        yield group, chain
        for child in group.print_group_child_assoc:
            stack.append((child.print_group_child, chain))


def viewer_reaches_group(viewer, group_id):
    """True when the viewer holds the print group, or holds a group above it."""
    return any(group.id == group_id for group, chain in viewer_print_group_paths(viewer))


def filter_print_group(viewer, group, geom_filter, geom_proj, user_roles, show_all):

    if not is_active_flag(group.is_active):
        return None

    group_roles = get_roles_names(group.roles, False)

    # Check roles permissions
    if not (len(group_roles) == 0 or constants.ROLE_ADMIN in user_roles or len(set(user_roles).intersection(group_roles)) > 0):
        return None

    # Check geom filter
    if geom_filter is not None and group.geometry_wkt is not None:
        geom_print = geo.transformGeom(loads(group.geometry_wkt), 'epsg:{0}'.format(PrintGroup.geometry_srid),
                                       geom_proj)
        if not geom_filter.intersects(geom_print):
            return None

    clone = {'id': group.id, 'title': group.title, 'description': group.description, 'children': [],
                 'allow_selection': group.select_prints, 'merge_prints': group.group_prints,
                 'prints': [], 'geom_wkt': group.geometry_wkt,
                 'resource_url': url_for('api.app_app_print_group_details', viewer_id=viewer.id,
                                         group_id=group.id)}

    for p in sorted(group.print_assoc, key=lambda x: x.order or 1):
        print = p.print

        if not is_active_flag(print.is_active):
            continue

        print_roles = get_roles_names(print.roles,False)

        if len(print_roles) == 0 or constants.ROLE_ADMIN in user_roles or \
                        len(set(user_roles).intersection(print_roles)) > 0:
            if geom_filter is None or print.geometry_wkt is None:
                layouts = []
                for l in print.layouts:
                    layouts.append({'id': l.id, 'format': l.format, 'orientation': l.orientation })

                clone.get('prints').append({'id': print.id, 'name': print.name, 'title': print.title,
                                                'description': print.description,
                                                'code': print.code, 'srid': print.srid, 'format': print.format,
                                                'orientation': print.orientation, 'layouts': layouts})
            elif len(print.geometry_wkt) > 0:
                geom_print = geo.transformGeom(loads(print.geometry_wkt), 'epsg:{0}'.format(Print.geometry_srid), geom_proj)
                if geom_filter.intersects(geom_print):
                    layouts = []
                    for l in print.layouts:
                        layouts.append({'id': l.id, 'format': l.format, 'orientation': l.orientation})

                    clone.get('prints').append({'id': print.id, 'name': print.name, 'title': print.title,
                        'description': print.description,
                        'code': print.code, 'srid': print.srid, 'format': print.format,
                        'orientation': print.orientation, 'layouts': layouts})

    for child in sorted(group.print_group_child_assoc, key=lambda x: x.order or 1):
        original_child = child.print_group_child

        clone_child = filter_print_group(viewer, original_child, geom_filter, geom_proj, user_roles, show_all)

        if clone_child:
            clone_child['order'] = child.order
            clone.get('children').append(clone_child)

    if len(clone.get('children')) > 0 or len(clone.get('prints')) > 0 or show_all:
        return clone
    else:
        return None


def fill_layouts_from_print_group(group, layouts):
    for prt in group.print_assoc:
        p = prt.print
        if all([p.format, p.orientation]) and {'format': p.format, 'orientation': p.orientation} not in layouts:
            layouts.append({'format': p.format, 'orientation': p.orientation})
        for l in p.layouts:
            if all([l.format, l.orientation]) and {'format': l.format, 'orientation': l.orientation} not in layouts:
                layouts.append({'format': l.format, 'orientation': l.orientation})

    for c in group.print_group_child_assoc:
        fill_layouts_from_print_group(c.print_group_child, layouts)


def build_viewer_config(record, user_roles, user=None, session=False):
    viewer_cfg = marshal(record, viewer_api_model)
    viewer_cfg['is_session'] = False

    site_settings_db = get_site_settings()

    #Load User Session (only if allowed and user is authenticated)
    if record and record.allow_user_session and user:
        viewer_session = UserViewerSession.query.\
            filter(UserViewerSession.viewer_id == record.id, UserViewerSession.user_id == user.id).one_or_none()

        if viewer_session:
            date_session = viewer_session.created_at
            if viewer_session.updated_at:
                date_session = viewer_session.updated_at
            viewer_cfg['session'] = { "id": viewer_session.id, "date": iso_utc(date_session) }

            if session:
                session_cfg = json.loads(viewer_session.config_json)
                viewer_cfg['config_json'] = session_cfg.get('config_json') if "config_json" in session_cfg \
                    else session_cfg
                viewer_cfg['session_layers'] = session_cfg.get('session_layers', [])
                viewer_cfg['is_session'] = True

    merge_shared_layers(viewer_cfg.get('config_json'), record.id if record else None)

    '''
     Apply components permissions
     '''
    if 'config_json' in viewer_cfg and 'components' in viewer_cfg['config_json']:
        cmps = []
        for cmp in viewer_cfg['config_json']['components']:
            cmp_roles = cmp['roles'] if 'roles' in cmp else []
            if len(cmp_roles) == 0 or constants.ROLE_ADMIN in user_roles or \
                            len(set(user_roles).intersection(cmp_roles)) > 0:
                cmps.append(cmp)

        viewer_cfg['config_json']['components'] = cmps

    '''
    Apply layers permissions
    '''
    if 'config_json' in viewer_cfg:
        layers = viewer_cfg.get('config_json').get('layers', [])
        exclude_layers = []
        for lyr in layers:
            lyr_roles = lyr.get('roles', [])
            if len(lyr_roles) > 0:
                if constants.ROLE_ADMIN not in user_roles and constants.ROLE_OWNER not in user_roles \
                        and len(set(user_roles).intersection(lyr_roles)) == 0:
                    exclude_layers.append(lyr['id'])
                    if lyr.get('type', None) == 'GROUP':
                        children = lyr.get('children', [])
                        for child in children:
                            exclude_layers.append(child)

        # Remove unauthorized layers
        if len(exclude_layers) > 0:
            final_layers = filter(lambda _l: _l.get('id', None) not in exclude_layers, layers)
            viewer_cfg['config_json']['layers'] = list(final_layers)

            checked_layers = viewer_cfg.get('config_json').get('checked', [])
            viewer_cfg['config_json']['checked'] = list(filter(lambda _c: _c not in exclude_layers, checked_layers))

            opened_layers = viewer_cfg.get('config_json').get('opened', [])
            viewer_cfg['config_json']['opened'] = list(filter(lambda _c: _c not in exclude_layers, opened_layers))

    '''
    Printing
    '''
    viewer_cfg['printing'] = {}

    viewer_cfg['printing']['prints'] = []
    for prt in sorted(record.print_assoc, key=lambda x: x.order or 1):
        if not is_active_flag(prt.print.is_active):
            continue
        print_roles = get_roles_names(prt.print.roles, False)
        if len(print_roles) == 0 or constants.ROLE_ADMIN in user_roles or \
                        len(set(user_roles).intersection(print_roles)) > 0:
            prt_cfg = marshal(prt.print, print_api_model)
            prt_cfg['order'] = prt.order
            viewer_cfg['printing']['prints'].append(prt_cfg)

    viewer_cfg['printing']['groups'] = []
    for grp in sorted(record.print_group_assoc, key=lambda x: x.order or 1):
        if not is_active_flag(grp.print_group.is_active):
            continue
        group_roles = get_roles_names(grp.print_group.roles, False)
        if len(group_roles) == 0 or constants.ROLE_ADMIN in user_roles or len(
                set(user_roles).intersection(group_roles)) > 0:

            grp_cfg = marshal(grp.print_group, print_group_api_model)
            grp_cfg['order'] = grp.order
            grp_cfg['resource_url'] = url_for('api.app_app_print_group_details',
                                               viewer_id=record.id, group_id=grp.print_group.id)
            viewer_cfg['printing']['groups'].append(grp_cfg)

    '''
    Set calculated properties
    '''
    if viewer_cfg and user and user.is_authenticated and user.id == record.owner_id:
        viewer_cfg['is_owner'] = True
    else:
        viewer_cfg['is_owner'] = False

    viewer_cfg['allow_anonymous'] = False
    for r in record.roles:
        if r.name == ROLE_ANONYMOUS:
            viewer_cfg['allow_anonymous'] = True
            break

    viewer_cfg['allow_add_layers'] = False
    if viewer_cfg.get('config_json', None) and viewer_cfg.get('config_json').get('components', None):
        for c in viewer_cfg.get('config_json').get('components'):
            if c.get('type', None) == 'ThemeWizard':
                viewer_cfg['allow_add_layers'] = True
                break

    #Get general settings
    #USER INFO
    if viewer_cfg and user and user.is_authenticated:
        viewer_cfg['user_info'] = {
            "user": user.id,
            "username": user.name,
            "name": user.name,
            "email": user.email
        }

    #INTEGRATED AUTHENTICATION
    authmode = False
    if hasattr(settings, 'INTEGRATED_AUTHENTICATION'):
        authmode = True if (settings.INTEGRATED_AUTHENTICATION or '').lower() == 'true' else False
    if 'integrated_authentication' in site_settings_db:
        authmode = True if (site_settings_db['integrated_authentication'] or '').lower() == 'true' else False
    viewer_cfg['integrated_authentication'] = authmode

    if (authmode):
        authkey = None
        if hasattr(settings, 'INTEGRATED_AUTHENTICATION_KEY'):
            authkey = settings.INTEGRATED_AUTHENTICATION_KEY or None
        if 'integrated_authentication_key' in site_settings_db:
            authkey = site_settings_db['integrated_authentication_key'] or None
        if authkey:
            viewer_cfg['integrated_authentication_key'] = authkey

    #MAXFILESIZE (KB)
    maxfilesize = 2048
    if hasattr(settings, 'UPLOAD_MAXFILESIZE'):
        maxfilesize = int(settings.UPLOAD_MAXFILESIZE)
    if 'upload_maxfilesize' in site_settings_db:
        maxfilesize = int(site_settings_db['upload_maxfilesize'])
    viewer_cfg['upload_maxfilesize'] = maxfilesize

    #CONTACT_INFO
    contact_info = None
    if hasattr(settings, 'CONTACT_INFO'):
        contact_info = settings.CONTACT_INFO
    if 'contact_info' in site_settings_db:
        contact_info = site_settings_db['contact_info']
    if contact_info:
        viewer_cfg['contact_info'] = contact_info

    #CAPTCHA
    captcha_site_key = get_config_value('CAPTCHA_SITE_KEY')
    if captcha_site_key:
        viewer_cfg['captcha_key'] = captcha_site_key

    return viewer_cfg


CONVERTED_LAYER_UUID = re.compile(r'[0-9a-f]{32}')


def data_layer_record(layer_uuid):
    """The user_data_layer row of layer_uuid, or None."""
    return UserDataLayer.query.filter(func.lower(UserDataLayer.uuid) == layer_uuid).one_or_none()


def materialize_data_layer(layer_uuid, user):
    """Copy the converted tmp files of layer_uuid into its one user_data_layer row and remove them. Returns the row."""
    filepath = os.path.join(settings.APP_TMP_DIR, layer_uuid + '.geojson')
    metadata_filepath = os.path.join(settings.APP_TMP_DIR, layer_uuid + '.metadata')
    try:
        with open(filepath, encoding="utf8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return data_layer_record(layer_uuid)
    metadata = None
    try:
        with open(metadata_filepath, encoding="utf8") as m:
            metadata = json.load(m)
    except FileNotFoundError:
        pass

    owner_id = user.id if user and user.is_authenticated else None
    table = UserDataLayer.__table__
    statement = pg_insert(table).values(
        uuid=layer_uuid, data_geojson=json.dumps(data), metadata_geojson=json.dumps(metadata) if metadata else None,
        is_private=False, allow_anonymous=True, is_active=True, created_at=utc_now(),
        id_user_create=owner_id, owner_id=owner_id,
    ).on_conflict_do_nothing(index_elements=[func.lower(table.c.uuid)])
    db.session.execute(statement)
    db.session.commit()

    for path in (filepath, metadata_filepath):
        try:
            os.remove(path)
        except OSError as e:
            logging.getLogger(__name__).debug(e)

    return data_layer_record(layer_uuid)


def get_data_layer(layer_id):
    data = None
    status = 200

    if not layer_id or layer_id.isdigit():
        return {}, 404
    layer_uuid = layer_id.lower()

    user = get_user(request)

    record = data_layer_record(layer_uuid)
    if not record and CONVERTED_LAYER_UUID.fullmatch(layer_uuid):
        record = materialize_data_layer(layer_uuid, user)
    if not record:
        return {}, 404

    record.last_access = utc_now()
    db.session.commit()

    if not record.is_active:
        return {}, 404

    if record.is_private:
        if not user:
            return {}, 401
        if not user.is_authenticated:
            return {}, 401
        elif record.owner_id and user.id != record.owner_id:
            return {}, 403

    if not record.allow_anonymous:
        if not user or not user.is_authenticated or not user.is_active:
            return {}, 401

    if record.data_geojson:
        data = json.loads(record.data_geojson)

    return data, status


def viewer_print_paths(viewer, prt):
    """Role lists of each path from the viewer to the print: listed, in a group, or named by a component."""
    print_roles = get_roles_names(prt.roles, False)
    paths = []
    if any(assoc.print_id == prt.id for assoc in viewer.print_assoc):
        paths.append([print_roles])
    for group, chain in viewer_print_group_paths(viewer):
        if any(assoc.print_id == prt.id for assoc in group.print_assoc):
            paths.append(chain + [print_roles])
    for chain in viewer_component_print_roles(viewer, prt.code):
        paths.append(chain + [print_roles])
    return paths


def viewer_component_print_roles(viewer, print_code):
    """Role lists of each component of the viewer config, or a child of one, whose config_json names print_code."""
    try:
        config = json.loads(viewer.config_json or '{}')
    except (TypeError, ValueError):
        return []
    if not isinstance(config, dict):
        return []
    found = []
    stack = [(cmp, []) for cmp in (config.get('components') or []) if isinstance(cmp, dict)]
    while stack:
        cmp, chain = stack.pop()
        chain = chain + [cmp.get('roles') or []]
        cmp_config = cmp.get('config_json')
        if isinstance(cmp_config, dict) and cmp_config.get('print_code') == print_code:
            found.append(chain)
        for child in cmp.get('children') or []:
            if isinstance(child, dict):
                stack.append((child, chain))
    return found


def check_viewer_print(viewer_id, print_code, user):
    """Returns (status, reason) for a print request on a viewer. Status 200 lets the print go on."""
    viewer = db.session.query(Viewer).filter(Viewer.id == viewer_id).one_or_none()
    if viewer is None:
        return 404, 'viewer not found'
    if viewer_hidden(viewer, user):
        return 404, 'viewer is inactive'
    has_permission, status, viewer_roles, user_roles = check_viewer_permissions(viewer, user)
    if not has_permission:
        return status, 'viewer roles'
    prt = db.session.query(Print).filter(Print.code == print_code).first()
    if prt is None:
        return 404, 'print not found'
    if not is_active_flag(prt.is_active):
        return 404, 'print is inactive'
    if constants.ROLE_ADMIN in user_roles:
        return 200, None
    paths = viewer_print_paths(viewer, prt)
    if not paths:
        return 404, 'viewer does not reach the print'
    if any(all(roles_allow(roles, user_roles) for roles in path) for path in paths):
        return 200, None
    return (403 if user and user.is_authenticated else 401), 'print roles'


def print_request_refusal(viewer_id, print_code, user):
    """Returns (body, status) when the print request is refused, else None. PRINT_GENERATE_CHECK sets the mode."""
    mode = print_check_mode()
    if mode == 'off':
        return None
    status, reason = check_viewer_print(viewer_id, print_code, user)
    if status == 200:
        return None
    logger.warning('Print request refused ({0}): viewer {1}, print {2}, user {3}, mode {4}'.format(
        reason, viewer_id, print_code, user.id if user else None, mode))
    if mode == 'log':
        return None
    message = PRINT_NOT_CONFIGURED if status == 404 else 'Sem permissão para emitir a planta solicitada.'
    return {"Success": False, "Message": message, "Data": None}, status


def print_request_user():
    """The caller of a print request: the X-API-KEY user, else the session user."""
    user = get_user(request)
    if user is None and current_user and current_user.is_authenticated:
        user = current_user
    return user


def get_app_viewer_print_generate(viewer_id, print_code):
    from app.modules.print.controllers import viewer_generate_pdf

    refusal = print_request_refusal(viewer_id, print_code, print_request_user())
    if refusal:
        return refusal

    data = viewer_generate_pdf(print_code, get_user(request))

    return data, 200


def start_app_viewer_print_job(viewer_id, print_code):
    from app.modules.print import jobs as print_jobs

    if db.session.query(Print.id).filter(Print.code == print_code).first() is None:
        return {"Success": False, "Message": PRINT_NOT_CONFIGURED, "Data": None}, 404

    user = print_request_user()

    refusal = print_request_refusal(viewer_id, print_code, user)
    if refusal:
        return refusal

    job_id = print_jobs.start_print_planta(request, print_code, user)

    return {"job_id": str(job_id)}, 202


def get_app_viewer_print_merge(viewer_id):
    user = None
    data = None
    status = 200

    from app.modules.print.controllers import viewer_merge_pdf

    user = get_user(request)

    data = viewer_merge_pdf(user)

    return data, status


def get_viewer_translations(viewer_id):
    data = None
    status = 200

    viewer = get_viewer_record(viewer_id)

    if not viewer or viewer_hidden(viewer, get_user(request)):
        return data, 404

    record = SiteSettings.query.\
            filter(SiteSettings.code.ilike('TRANSLATIONS_' + viewer.name)).one_or_none()
    if record:
        try:
            data = json.loads(record.setting_value)
            return data, status
        except:
            pass

    record = SiteSettings.query. \
        filter(SiteSettings.code.ilike('TRANSLATIONS')).one_or_none()
    if record:
        try:
            data = json.loads(record.setting_value)
            return data, status
        except:
            pass

    return None, status

    '''
    data = {
        "common": {
            "en": {
                "viewer_translations": "viewer_translations EN"
            },
            "pt": {
                "viewer_translations": "viewer_translation PT"
            }
        },
        "DataForm": {
            "en": {
                "teste": "teste2EN",
                "teste_dataform": "Teste DataForm EN",
                "Alojamento Local": "Alojamento Local1",
                "Bar": "Bar1",
                "FooBar": "FooBar1"
            },
            "pt": {
                "teste": "teste2PT",
                "teste_dataform": "Teste DataForm PT",
                "Alojamento Local": "Alojamento Local2",
                "Bar": "Bar2",
                "FooBar": "FooBar2"
            }
        },
        "lists": {
            "en": {
                "housing": {
                    "Alojamento Local": "Alojamento Local11",
                    "Bar": "Bar11",
                    "FooBar": "FooBar11",
                    "Apartamento": "Apartamento11",
                    "Moradia": "Motaria11"
                }
            },
            "pt": {
                "housing": {
                    "Alojamento Local": "Alojamento Local21",
                    "Bar": "Bar21",
                    "FooBar": "FooBar21",
                    "Apartamento": "Apartamento21",
                    "Moradia": "Moradia21"
                }
            }
        }
    }
    '''


def get_viewer_content(content_id):
    status = 200

    record = ViewerContent.query.filter(ViewerContent.id == content_id).one_or_none()

    if record is None or record.active is False:
        return None, 404

    if record.roles:
        user = get_user(request)

        user_roles = get_user_roles(user)

        if len(record.roles) > 0 and constants.ROLE_ADMIN not in user_roles and \
                len(set(user_roles).intersection(record.roles)) == 0:
            if user and user.is_authenticated:
                return None, 403
            else:
                return None, 401

    data = record.content
    try:
        data = json.loads(record.content)
        if record.template:
            data = render_template_string(record.template, data=data)
            try:
                data = json.loads(data)
            except:
                pass
    except:
        pass

    return data, status


def get_app_backoffice():
    user = get_user(request)

    record = None
    backoffice_cfg = None
    status = 200

    if not user:
        return {}, 401

    has_permission = False
    backoffice_roles = []
    user_roles = []

    has_permission, status, backoffice_roles, user_roles = check_backoffice_permissions(user)

    if not has_permission:
        return {}, 403

    def filter_actions(actions):
        ret_actions = [d for d in actions if ('roles' not in d) or (len(set(d['roles']).intersection(user_roles)) > 0)]

        for a in ret_actions:
            if 'items' in a:
                a['items'] = filter_actions(a['items'])
                #if len(a['items']) < 1:
                #    del a['items']

        return ret_actions

    backoffice_cfg = json.loads( json.dumps(current_app.config.get('BACKOFFICE_CONFIG')))
    menu_actions = backoffice_cfg.get('config').get('menu')

    menu_actions_filter = filter_actions(menu_actions)
    menu_actions_filter = [d for d in menu_actions_filter if ('items' not in d) or len(d['items']) > 0]

    backoffice_cfg.get('config')['menu'] = menu_actions_filter

    #-- Get Coordinate Systems --
    coord_sys_records = db.session.query(CoordinateSystems).all()
    if coord_sys_records:
        crs_data = marshal(coord_sys_records, generic_api_model)
        backoffice_cfg.get('config')['coordinate_systems'] = crs_data
    #-- End --

    #-- Get Notifications --
    notifications = get_new_notifications()
    backoffice_cfg.get('config')['notifications'] = { "total": notifications if notifications is not None else 0}

    #-- Stats --
    if 'stats' in backoffice_cfg.get('config'):
        is_admin = can_see_all_stats(user)

        if not is_admin or (is_admin and not 'viewers' in backoffice_cfg.get('config')['stats']):
            qy = db.session.query(Viewer.id, Viewer.name)
            if not is_admin:
                backoffice_cfg.get('config')['stats']['viewers'] = None
                if user:
                    owner_id = user.id
                    if owner_id:
                        qy = qy.filter(Viewer.owner_id == owner_id)

            viewers_records = qy.order_by('name').all()
            if viewers_records and len(viewers_records) < 250:
                viewers_data = list(map(lambda r: {"value": str(r.id), "label": r.name}, viewers_records))

                backoffice_cfg.get('config')['stats']['viewers'] = viewers_data

    # UserId
    backoffice_cfg['user'] = {"id": user.id}

    auditoria.log_backoffice_async(current_app._get_current_object(), auditoria.EnumAuditOperation.BackOffice,
                                   user.id if user else None)

    return backoffice_cfg, status


def check_backoffice_permissions(user):
    has_permission = True
    status = 200

    '''
    viewer_roles = get_roles_names(viewer.roles, False)
    user_roles = get_user_roles(user)

    if len(viewer_roles) > 0 and constants.ROLE_ADMIN not in user_roles and \
                    len(set(user_roles).intersection(viewer_roles)) == 0:
        has_permission = False
        if user and user.is_authenticated:
            status = 403
        else:
            status = 401

    return has_permission, status, viewer_roles, user_roles
    '''

    backoffice_roles = [ constants.ROLE_AUTHENTICATED ]
    #backoffice_roles = [ constants.ROLE_MANAGER ]

    user_roles = get_user_roles(user)

    if constants.ROLE_ADMIN not in user_roles and len(set(user_roles).intersection(backoffice_roles)) == 0:
        has_permission = False
        if user and user.is_authenticated and user.is_active:
            status = 403
        else:
            status = 401

    return has_permission, status, backoffice_roles, user_roles


def _mail_list(value):
    if not value:
        return []
    if isinstance(value, str):
        value = value.split(',')
    return [m.strip() for m in value if m and m.strip()]


def get_contact_admin_recipients(viewer):
    """Contacto admin mail: the send switch, the typed and role user mails deduped, and the viewer roles."""
    config = current_app.config
    send = bool(config.get('SCALARGIS_SEND_EMAIL_NOTIFICATIONS_ADMIN'))
    typed = _mail_list(config.get('SCALARGIS_EMAIL_NOTIFICATIONS_ADMIN'))
    roles = []
    if viewer is not None:
        if send and viewer.send_email_notifications_admin is not None:
            send = bool(viewer.send_email_notifications_admin)
        if viewer.email_notifications_admin is not None:
            typed = _mail_list(viewer.email_notifications_admin)
        roles = [r for r in (viewer.email_notifications_admin_roles or []) if r]

    users = []
    if roles:
        for role in db.session.query(Role).filter(Role.name.in_(roles)).all():
            users.extend(role.users)
            for group in role.groups:
                users.extend(group.users)

    emails = []
    seen = set()
    for mail in typed + [u.email.strip() for u in users if u.active and u.email and u.email.strip()]:
        if mail.lower() not in seen:
            seen.add(mail.lower())
            emails.append(mail)

    return {'send': send, 'emails': emails, 'roles': roles}


def send_email_notification(viewer_id, notification_id, notification_uuid, author_name, author_email,
                            message_text, message_date, attachments = None):
    # TODO: use more elegant import
    from app.main import app as main_app

    notification_url = url_for('backoffice.index', path='notifications/edit/{}'.format(str(notification_id)))

    #Send email to notification author
    message_html = render_template("/v1/map/notification/email_map_issue_user.html",
                                   APP_HOST_URL=get_host_url(),
                                   APP_SCRIPT_ROOT=get_script_root(),
                                   APP_BASE_URL=get_base_url(),
                                   notification_id=notification_id, notification_uuid=notification_uuid,
                                   message_text=message_text, message_date=message_date,
                                   notification_url=notification_url)

    # Send email to notification admins
    if 'SCALARGIS_SEND_EMAIL_NOTIFICATIONS_USER' in current_app.config.keys() and current_app.config['SCALARGIS_SEND_EMAIL_NOTIFICATIONS_USER']:
        send_mail(main_app, [author_email], 'Confirmação de Envio de Pedido/Participação', message_html)

    viewer = db.session.query(Viewer).filter(Viewer.id == viewer_id).first() if viewer_id else None
    recipients = get_contact_admin_recipients(viewer)

    if recipients['send'] and recipients['emails']:
        message_html = render_template("/v1/map/notification/email_map_issue_admin.html",
                                       APP_HOST_URL=get_host_url(),
                                       APP_SCRIPT_ROOT=get_script_root(),
                                       APP_BASE_URL=get_base_url(),
                                       notification_id=notification_id, notification_uuid=notification_uuid,
                                       message_text=message_text, message_date=message_date,
                                       notification_url=notification_url)
        send_mail(main_app, recipients['emails'],
                  '{} - {}'.format('Notificação de mensagem do formulário de contacto', viewer.title if viewer else ''),
                  message_html=message_html, message_text=None, attachments=attachments)
