from __future__ import annotations

from .normalized import normalize_name
from .permission import Permission
from devpi_common.types import cached_property
from devpi_common.types import ensure_unicode
from devpi_server.auth import Auth
from devpi_server.config import hookimpl
from devpi_server.config import traced_pluggy_call
from devpi_server.model import BaseStage
from devpi_server.model import UpstreamError
from devpi_server.replica import REPLICA_USER_NAME
from devpi_server.views import abort
from pyramid.authorization import ACLHelper
from pyramid.authorization import Allow
from pyramid.authorization import Authenticated
from pyramid.authorization import Deny
from pyramid.authorization import Everyone
from pyramid.httpexceptions import HTTPFound
from pyramid.interfaces import ISecurityPolicy
from pyramid.request import RequestLocalCache
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from .main import XOM


class RootFactory:
    def __init__(self, request, context=None):
        self.request = request
        if context is not None:
            if not isinstance(context, BaseStage):
                raise TypeError("context must be a stage")
        self.context = context
        self.xom = request.registry['xom']
        self.principals_user_create = self.xom.config.principals_user_create
        self.restrict_modify = self.xom.config.restrict_modify
        self.hook = self.xom.config.hook

    def __repr__(self) -> str:
        cls = self.__class__
        return (
            f"<{cls.__module__}.{cls.__name__} "
            f"username={self.username!r} "
            f"index={self.index!r}>")

    @property
    def model(self):
        return self.xom.model

    @cached_property
    def _user(self):
        if self.username:
            return self.model.get_user(self.username)

    @cached_property
    def _stage(self):
        if self.username and self.index:
            return self.model.getstage(self.username, self.index)

    @cached_property
    def matchdict(self):
        result: dict[str, object] = {}
        if not self.request.matchdict:
            return result
        for k, v in self.request.matchdict.items():
            if hasattr(v, 'rstrip'):
                v = v.rstrip('/')
            result[k] = v
        return result

    @cached_property
    def __acl__(self):
        acl = [
            (Allow, Everyone, Permission.UserLogin),
            (Allow, REPLICA_USER_NAME, Permission.PkgRead),
        ]
        if self.restrict_modify is None:
            acl.extend(
                [
                    *(
                        (Allow, p, Permission.UserCreate)
                        for p in self.principals_user_create
                    ),
                    (Allow, "root", Permission.UserModify),
                    (Allow, "root", Permission.UserModifyPassword),
                    (Allow, "root", Permission.IndexCreate),
                ]
            )
            if self.username:
                if self.username != 'root':
                    acl.extend(
                        [
                            (Allow, "root", Permission.UserDelete),
                            (Allow, self.username, Permission.UserDelete),
                        ]
                    )
                acl.extend(
                    [
                        (Allow, self.username, Permission.UserModify),
                        (Allow, self.username, Permission.UserModifyPassword),
                        (Allow, self.username, Permission.IndexCreate),
                    ]
                )
        else:
            if self.username:
                acl.extend(
                    [
                        (Allow, self.username, Permission.UserModifyPassword),
                    ]
                )
            for principal in self.restrict_modify:
                if self.username and self.username != principal:
                    # prevent --restrict-modify users from removing themselves
                    acl.append((Allow, principal, Permission.UserDelete))
                acl.extend(
                    [
                        (Allow, principal, Permission.UserCreate),
                        (Allow, principal, Permission.UserModify),
                        (Allow, principal, Permission.UserModifyPassword),
                        (Allow, principal, Permission.IndexCreate),
                    ]
                )
        stage = self._stage
        if stage:
            acl.extend(stage.__acl__())
        all_denials = self.hook.devpiserver_auth_denials(
            request=self.request, acl=tuple(acl), user=self._user, stage=stage
        )
        if all_denials:
            denials = set().union(*all_denials)
            if denials:
                acl[:0] = [
                    (Deny, principal, permission) for principal, permission in denials
                ]
        return tuple(acl)

    def getstage(self, user, index):
        stage = self.model.getstage(user, index)
        if not stage:
            abort(self.request, 404,
                  "The stage %s/%s could not be found." % (user, index))
        return stage

    def get_versiondata(self, project=None, version=None, perstage=False):
        if project is None:
            project = self.project
        if version is None:
            version = self.version
        if perstage:
            get = self.stage.get_versiondata_perstage
            msg = f" on stage {self.index!r}"
        else:
            get = self.stage.get_versiondata
            msg = ""
        try:
            verdata = get(project, version)
        except UpstreamError as e:
            abort(self.request, 502, str(e))
        if not verdata:
            abort(
                self.request, 404,
                "The version %s of project %s does not exist%s." % (
                    self.version, project, msg))
        return verdata

    def list_versions(self, project=None, perstage=False):
        if project is None:
            project = self.project
        try:
            if perstage:
                res = self.stage.list_versions_perstage(project)
            else:
                res = self.stage.list_versions(project)
        except UpstreamError as e:
            abort(self.request, 502, str(e))
        if not res and not self.stage.has_project(project):
            abort(self.request, 404, f"no project {project.original!r}")
        return res

    @cached_property
    def index(self):
        if self.context is not None:
            return self.context.index
        return self.matchdict.get('index')

    @cached_property
    def project(self):
        project = self.matchdict.get('project')
        if project is None:
            return

        # redirect GETs to non-normalized projects
        n_project = normalize_name(project)
        if n_project != project and self.request.method == 'GET':
            new_matchdict = dict(self.request.matchdict)
            new_matchdict['project'] = n_project
            route_name = self.request.matched_route.name
            url = self.request.route_url(route_name, **new_matchdict)
            raise HTTPFound(location=url)
        return n_project

    @cached_property
    def verified_project(self):
        name = self.project
        try:
            if not self.stage.has_project(name):
                abort(self.request, 404, f"The project {name} does not exist.")
        except UpstreamError as e:
            abort(self.request, 502, str(e))
        return name

    @cached_property
    def version(self):
        version = self.matchdict.get('version')
        if version is None:
            return
        return ensure_unicode(version)

    @cached_property
    def stage(self):
        stage = self._stage
        if not stage:
            abort(
                self.request, 404, "The stage %s/%s could not be found." % (
                    self.username, self.index))
        return stage

    @cached_property
    def user(self):
        user = self._user
        if not user:
            abort(self.request, 404, "no user %r" % self.username)
        return user

    @cached_property
    def username(self):
        if self.context is not None:
            return self.context.username
        return self.matchdict.get('user')


class CredentialsIdentity:
    def __init__(self, username: str, groups: list[str]) -> None:
        self.username = username
        self.groups = groups


class DevpiSecurityPolicy:
    def __init__(self, xom: XOM) -> None:
        self.realm = "pypi"
        self.auth = Auth(xom, xom.config.get_auth_secret())
        self.hook = xom.config.hook
        self.identity_cache = RequestLocalCache(self.load_identity)

    def remember(self, request, userid, **kw):
        # A no-op. Devpi authentication does not provide a protocol for
        # remembering the user. Credentials are sent on every request.
        return []

    def forget(self, request, **kw):
        return [('WWW-Authenticate', 'Basic realm="%s"' % self.realm)]

    def _get_credentials(self, request):
        return traced_pluggy_call(
            self.hook.devpiserver_get_credentials,
            request=request)

    def load_identity(self, request):
        (credentials, plugin_names) = self._get_credentials(request)
        credential_plugin_name = plugin_names[0] if plugin_names else None
        (result, plugin_names) = traced_pluggy_call(
            self.hook.devpiserver_get_identity,
            request=request, credentials=credentials)
        identity_plugin_name = plugin_names[0] if plugin_names else None
        self.hook.devpiserver_identity_loaded(
            request=request,
            credential_plugin_name=credential_plugin_name,
            identity_plugin_name=identity_plugin_name,
            identity=result)
        return result

    def identity(self, request):
        return self.identity_cache.get_or_create(request)

    def authenticated_userid(self, request):
        # defer to the identity logic to determine if the user id logged in
        # and return None if they are not
        identity = request.identity
        if identity is not None:
            return identity.username

    def permits(self, request, context, permission):
        # use the identity to build a list of principals, and pass them
        # to the ACLHelper to determine allowed/denied
        identity = request.identity
        principals = set([Everyone])
        if identity is not None:
            principals.add(Authenticated)
            principals.add(identity.username)
            principals.update(":" + g for g in identity.groups)
        if not isinstance(context, RootFactory):
            context = RootFactory(request, context)
        return ACLHelper().permits(context, principals, permission)


@hookimpl(trylast=True)
def devpiserver_get_identity(request, credentials):
    if credentials is None:
        return
    policy = request.registry.getUtility(ISecurityPolicy)
    result = policy.auth._get_auth_status(*credentials, request=request)
    status = result["status"]
    if status != "ok":
        return
    return CredentialsIdentity(
        credentials[0], result.get("groups", []))
