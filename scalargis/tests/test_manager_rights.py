import uuid

import pytest
from flask import Blueprint, Flask
from flask_restx import Api
from flask_security import Security, SQLAlchemyUserDatastore
from sqlalchemy import event

from app.database import db
from app.models.security import Role, User
from app.models.portal import SiteSettings
from app.api.v1.endpoints import ns_portal, ns_security
from app.utils import security as app_security, tokens
from app.utils.constants import ROLE_ADMIN, ROLE_MANAGER
from tests.test_owner_gates import create_tables, geometry_functions


@pytest.fixture
def client(tmp_path):
    flask_app = Flask('manager-rights-test')
    flask_app.config.from_object('instance.default')
    flask_app.config.update(SQLALCHEMY_DATABASE_URI='sqlite:///:memory:', SQLALCHEMY_TRACK_MODIFICATIONS=False,
                            SQLALCHEMY_ENGINE_OPTIONS={}, SECURITY_PASSWORD_HASH='pbkdf2_sha512', TESTING=True,
                            SECRET_KEY='test', SECURITY_PASSWORD_SALT='test',
                            EMAIL_NOTIFICATIONS_FOLDER=str(tmp_path))
    flask_app.config['SECURITY_USER_IDENTITY_ATTRIBUTES'] = app_security.identity_attributes(
        flask_app.config.get('SECURITY_USER_IDENTITY_ATTRIBUTES'))
    db.init_app(flask_app)
    datastore = SQLAlchemyUserDatastore(db, User, Role)
    Security(flask_app, datastore)
    blueprint = Blueprint('api', 'manager-rights-api', url_prefix='/api')
    api = Api(blueprint)
    api.add_namespace(ns_portal)
    api.add_namespace(ns_security)
    flask_app.register_blueprint(blueprint)
    with flask_app.app_context():
        event.listen(db.engine, 'connect', geometry_functions)
        db.engine.dispose()
        create_tables()
        admin_role = datastore.create_role(name=ROLE_ADMIN)
        manager_role = datastore.create_role(name=ROLE_MANAGER)
        for name in ('root', 'boss'):
            datastore.create_user(username=name, email=name + '@example.org', password='x-' + name, active=True,
                                  fs_uniquifier=uuid.uuid4().hex)
        db.session.commit()
        datastore.add_role_to_user(User.query.filter_by(username='root').one(), admin_role)
        datastore.add_role_to_user(User.query.filter_by(username='boss').one(), manager_role)
        db.session.add(SiteSettings(id=1, code='SITE_CONFIG', name='Site', setting_value='{}'))
        db.session.commit()
        yield flask_app.test_client()
        db.session.remove()


def key(username):
    return {'X-API-KEY': tokens.auth_token(User.query.filter_by(username=username).one())}


def role_names(username):
    db.session.expire_all()
    return sorted(r.name for r in User.query.filter_by(username=username).one().roles)


def test_manager_cannot_give_admin(client):
    boss = User.query.filter_by(username='boss').one()
    admin = Role.query.filter_by(name=ROLE_ADMIN).one()
    roles = [admin.id]

    assert client.put(f'/api/security/users/{boss.id}', json={'username': 'boss', 'email': 'boss@example.org',
                      'roles': roles}, headers=key('boss')).status_code == 401
    assert client.post('/api/security/users', json={'username': 'mole', 'email': 'mole@example.org',
                       'password': 'x-mole-long-1', 'roles': roles}, headers=key('boss')).status_code == 401
    assert client.post('/api/security/roles', json={'name': 'Other'}, headers=key('boss')).status_code == 401
    assert client.post('/api/security/groups', json={'name': 'Team', 'roles': roles},
                       headers=key('boss')).status_code == 401

    assert role_names('boss') == [ROLE_MANAGER]
    assert User.query.filter_by(username='mole').first() is None


def test_manager_cannot_change_site_settings(client):
    assert client.get('/api/portal/settings/site', headers=key('boss')).status_code == 401
    assert client.put('/api/portal/settings/site/1', json={'setting_value': '{"x": 1}'},
                      headers=key('boss')).status_code == 401
    db.session.expire_all()
    assert db.session.get(SiteSettings, 1).setting_value == '{}'

