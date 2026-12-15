from __future__ import annotations

from .auth import hash_password
from .auth import verify_and_update_password_hash
from .compat import StrEnum
from .config import hookimpl
from .filestore import Digests
from .filestore import FileEntry
from .filestore import get_hash_spec
from .keyfs_types import InvalidRelPathError
from .log import threadlog
from .markers import NotSet
from .markers import notset
from .markers import unknown
from .normalized import normalize_name
from .permission import Permission
from .readonly import DictViewReadonly
from .readonly import SetViewReadonly
from .readonly import get_mutable_deepcopy
from abc import abstractmethod
from contextlib import suppress
from devpi_common.metadata import get_latest_version
from devpi_common.metadata import parse_version
from devpi_common.metadata import splitbasename
from devpi_common.types import VersionStr
from devpi_common.types import cached_property
from devpi_common.types import ensure_unicode
from devpi_common.types import parse_hash_spec
from devpi_common.url import URL
from devpi_common.validation import validate_metadata
from functools import total_ordering
from itertools import zip_longest
from operator import iconcat
from pathlib import Path
from pyramid.authorization import Allow
from pyramid.authorization import Authenticated
from pyramid.authorization import Everyone
from time import gmtime
from time import strftime
from typing import TYPE_CHECKING
from typing import cast
import functools
import getpass
import json
import re
import warnings


if TYPE_CHECKING:
    from .filestore import BaseFileEntry
    from .filestore import FileStore
    from .filestore import MutableFileEntry
    from .interfaces import ContentOrFile
    from .keyfs import KeyFS
    from .keyfs_types import PTypedKey
    from .keyfs_types import RelPath
    from .keyfs_types import TypedKey
    from .main import XOM
    from .markers import Unknown
    from .normalized import NormalizedName
    from collections.abc import Sequence
    from devpi_common.metadata import Version
    from typing import Any
    from typing import Literal
    from typing import Union

    LinksList = list[tuple[str, str]]
    RequiresPython = Union[str, None]
    RequiresPythonList = list[RequiresPython]
    Yanked = Union[Literal[True], str, None]
    YankedList = list[Yanked]
    JoinedLink = tuple[str, str, RequiresPython, Yanked]
    JoinedLinkList = list[JoinedLink]


class Rel(StrEnum):
    DocZip = "doczip"
    ReleaseFile = "releasefile"
    ToxResult = "toxresult"


def join_links_data(
    links: LinksList, requires_python: RequiresPythonList, yanked: YankedList
) -> JoinedLinkList:
    # build list of (key, href, require_python, yanked) tuples
    result = []
    for link, require_python, link_yanked in zip_longest(
        links, requires_python, yanked, fillvalue=None
    ):
        assert link is not None
        result.append((*link, require_python, link_yanked))
    return result


def apply_filter_iter(items, filter_iter):
    for item in items:
        if next(filter_iter, True):
            yield item


def run_passwd(root, username):
    user = root.get_user(username)
    log = threadlog
    if user is None:
        log.error("user %r not found", username)
        return 1
    for i in range(3):
        pwd = getpass.getpass("enter password for %s: " % user.name)
        pwd2 = getpass.getpass("repeat password for %s: " % user.name)
        if pwd != pwd2:
            log.error("password don't match")
        else:
            break
    else:
        log.error("no password set")
        return 1
    user.modify(password=pwd)


class RemoveValue(object):
    """ Marker object for index configuration keys to remove. """


class ModelException(Exception):
    """ Base Exception. """
    def __init__(self, msg, *args):
        if args:
            msg = msg % args
        self.msg = msg
        Exception.__init__(self, msg)


class InvalidUser(ModelException):
    """ If a username is invalid or already in use. """


class InvalidIndex(ModelException):
    """ If a indexname is invalid or already in use. """


class ReadonlyIndex(ModelException):
    """ If a indexname is invalid or already in use. """


class NotFound(ModelException):
    """ If a project or version cannot be found. """


class UpstreamError(ModelException):
    """ If an upstream could not be reached or didn't respond correctly. """


class UpstreamNotFoundError(UpstreamError):
    """ If upstream returned a not found error. """


class UpstreamNotModified(ModelException):
    """ If upstream returned a not modified reply. """
    def __init__(self, msg, *args, etag=None):
        super().__init__(msg, *args)
        self.etag = etag


class MissesRegistration(ModelException):
    """ A prior registration of release metadata is required. """


class MissesVersion(ModelException):
    """ A version number is required. """


class NonVolatile(ModelException):
    """ A release is overwritten on a non volatile index. """

    link: ELink  # the conflicting link


class RootModel:
    """ per-process root model object. """

    def __init__(self, xom: XOM) -> None:
        self.xom = xom
        self.keyfs = xom.keyfs

    def create_user(self, username, password, **kwargs):
        userlist = cast("TypedKey[set]", self.keyfs.USERLIST).get_mutable()
        if username in userlist:
            raise InvalidUser("username '%s' already exists" % username)
        if not is_valid_name(username):
            raise InvalidUser(
                "username '%s' contains characters that aren't allowed. "
                "Any ascii symbol besides -.@_ is blocked." % username)
        user = User(self, username)
        kwargs.update(created=strftime("%Y-%m-%dT%H:%M:%SZ", gmtime()))
        user._modify(password=password, **kwargs)
        userlist.add(username)
        cast("TypedKey[set]", self.keyfs.USERLIST).set(userlist)
        if "email" in kwargs:
            threadlog.info("created user %r with email %r" % (username, kwargs["email"]))
        else:
            threadlog.info("created user %r" % username)
        # Call any user created hooks, passing along the newly created user object.
        self.xom.config.hook.devpiserver_user_created(user=user)
        return user

    def create_stage(self, user, index, type="stage", **kwargs):
        if index in user.get().get("indexes", {}):
            raise InvalidIndex("indexname '%s' already exists" % index)
        if not is_valid_name(index):
            raise InvalidIndex(
                "indexname '%s' contains characters that aren't allowed. "
                "Any ascii symbol besides -.@_ is blocked." % index)
        stage = user._getstage(index, type, {"type": type})
        if isinstance(stage.customizer, UnknownCustomizer):
            raise InvalidIndexconfig("unknown index type %r" % type)
        # apply default values for new indexes
        for key, value in stage.get_default_config_items():
            kwargs.setdefault(key, value)
        # apply default values from customizer class for new indexes
        for key, value in stage.customizer.get_default_config_items():
            kwargs.setdefault(key, value)
        stage._modify(**kwargs)
        threadlog.info("created index %s: %s", stage.name, stage.ixconfig)
        return stage

    def delete_user(self, username: str) -> None:
        with cast("TypedKey[set]", self.keyfs.USERLIST).update() as userlist:
            userlist.remove(username)

    def delete_stage(self, username: str, index: str) -> None:
        user = self.get_user(username)
        if user is None:
            threadlog.info("user %s does not exist", username)
            return
        with user.key.update() as userconfig:
            indexes = userconfig.get("indexes", {})
            if index not in indexes:
                threadlog.info("index %s/%s does not exist", username, index)
                return
            del indexes[index]
            self.xom.del_singletons(f"{username}/{index}")

    def get_index(self, user: str, index: str | None = None) -> BaseStage | None:
        return self.getstage(user, index)

    def get_user(self, name: str) -> User | None:
        user = User(self, name)
        with suppress(InvalidRelPathError):
            if user.key.exists():
                return user
        return None

    def get_userlist(self):
        return [
            User(self, name)
            for name in cast("TypedKey[set]", self.keyfs.USERLIST).get()
        ]

    def get_usernames(self):
        return set(user.name for user in self.get_userlist())

    def _get_user_and_index(self, user, index=None):
        assert isinstance(user, str)
        if index is None:
            assert not user.startswith('/')
            assert not user.endswith('/')
            user, index = user.split("/")
        else:
            assert isinstance(index, str)
        return user, index

    def getstage(self, user: str, index: str | None = None) -> BaseStage | None:
        (username, indexname) = self._get_user_and_index(user, index)
        _user = self.get_user(username)
        if _user is None:
            return None
        ixconfig = _user.get()["indexes"].get(indexname, {})
        if not ixconfig:
            return None
        return _user._getstage(indexname, ixconfig["type"], ixconfig)


def ensure_boolean(value):
    if isinstance(value, bool):
        return value
    if not hasattr(value, "lower"):
        raise InvalidIndexconfig("Unknown boolean value %r." % value)
    if value.lower() in ["false", "no"]:
        return False
    if value.lower() in ["true", "yes"]:
        return True
    raise InvalidIndexconfig("Unknown boolean value '%s'." % value)


def ensure_list(data):
    if isinstance(data, (list, tuple, set)):
        return list(data)
    if not hasattr(data, "split"):
        raise InvalidIndexconfig("Unknown list value %r." % data)
    # split and remove empty
    return list(filter(None, (x.strip() for x in data.split(","))))


class ACLList(list):
    # marker class for devpiserver_indexconfig_defaults
    pass


def ensure_acl_list(data):
    data = ensure_list(data)
    for index, name in enumerate(data):
        if name.upper() in (':ANONYMOUS:', ':AUTHENTICATED:'):
            data[index] = name.upper()
    return data


def normalize_whitelist_name(name):
    if name == '*':
        return name
    return normalize_name(name)


def get_stage_customizer_classes(xom):
    customizer_classes: list[tuple[str, type]] = functools.reduce(
        iconcat, xom.config.hook.devpiserver_get_stage_customizer_classes(), []
    )
    return dict(customizer_classes)


def get_stage_customizer_class(xom, index_type):
    index_customizers = get_stage_customizer_classes(xom)
    cls = index_customizers.get(index_type)
    if cls is None:
        threadlog.warn("unknown index type %r" % index_type)
        cls = UnknownCustomizer
    if not issubclass(cls, BaseStageCustomizer):
        # we add the BaseStageCustomizer here to keep plugins simpler
        cls = type(
            cls.__name__,
            (cls, BaseStageCustomizer),
            dict(cls.__dict__))
    cls.InvalidIndex = InvalidIndex
    cls.InvalidIndexconfig = InvalidIndexconfig
    cls.ReadonlyIndex = ReadonlyIndex
    return cls


name_char_blocklist_regexp = re.compile(
    r'[\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\x0c\r\x0e\x0f'
    r'\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f'
    r' !"#$%&\'()*+,/:;<=>?\[\\\\\]^`{|}~]')


def is_valid_name(name: str) -> bool:
    return not (name in {".", ".."} or name_char_blocklist_regexp.search(name))


class InvalidUserconfig(Exception):
    def __init__(self, messages):
        if isinstance(messages, str):
            messages = [messages]
        self.messages = messages
        Exception.__init__(self, messages)


class User:
    keyfs: KeyFS

    # ignored_keys are skipped on create and modify
    ignored_keys = frozenset(('indexes', 'username'))
    # info keys are updated on create and modify and input is ignored
    info_keys = frozenset(('created', 'modified'))
    hidden_keys = frozenset((
        "password", "pwhash", "pwsalt"))
    public_keys = frozenset((
        "custom_data", "description", "email", "title"))
    # allowed_keys can be modified
    allowed_keys = hidden_keys.union(public_keys)
    known_keys = allowed_keys.union(ignored_keys, info_keys)
    # modification update keys control which changed keys will trigger
    # an update of the modified key
    modification_update_keys = known_keys - info_keys.union(ignored_keys)
    # visible_keys are returned via json
    visible_keys = ignored_keys.union(info_keys, public_keys)

    def __init__(self, parent: RootModel, name: str) -> None:
        self.parent = parent
        self.keyfs = parent.keyfs
        self.xom = parent.xom
        self.name = name

    @property
    def key(self) -> TypedKey[dict]:
        return cast("PTypedKey[dict]", self.keyfs.USER)(user=self.name)

    def get_cleaned_config(self, **kwargs):
        result = {}
        for key in self.allowed_keys:
            if key not in kwargs:
                continue
            result[key] = kwargs[key]
        return result

    def validate_config(self, **kwargs):
        unknown_keys = set(kwargs) - self.known_keys
        if unknown_keys:
            raise InvalidUserconfig(
                "Unknown keys in user config: %s" % ", ".join(unknown_keys))

    def _set(self, newuserconfig: dict) -> None:
        with self.key.update() as userconfig:
            userconfig.update(newuserconfig)
            threadlog.info("internal: set user information %r", self.name)

    def _modify(self, password=None, pwhash=None, **kwargs):
        self.validate_config(**kwargs)
        modified: dict[str, object] = {}
        with self.key.update() as userconfig:
            if password is not None or pwhash:
                self._setpassword(userconfig, password, pwhash=pwhash)
                modified["password"] = "*******"  # noqa: S105
                kwargs['pwsalt'] = None
            for key, value in kwargs.items():
                key = ensure_unicode(key)
                if value:
                    if userconfig.get(key, notset) != value:
                        userconfig[key] = value
                        if key in self.hidden_keys:
                            value = "*******"
                        modified[key] = value
                elif key in userconfig:
                    del userconfig[key]
                    modified[key] = None
            userconfig.setdefault("indexes", {})
            if self.modification_update_keys.intersection(modified):
                if "created" not in userconfig:
                    # old data will be set to epoch
                    modified["created"] = userconfig["created"] = "1970-01-01T00:00:00Z"
                if "created" not in kwargs:
                    # only set modified if not created at the same time
                    modified_ts = strftime("%Y-%m-%dT%H:%M:%SZ", gmtime())
                    modified["modified"] = userconfig["modified"] = modified_ts
        return ["%s=%s" % (k, v) for k, v in sorted(modified.items())]

    def modify(self, **kwargs):
        kwargs = self.get_cleaned_config(**kwargs)
        modified = self._modify(**kwargs)
        threadlog.info("modified user %r: %s", self.name,
                       ", ".join(modified))

    def _setpassword(self, userconfig, password, pwhash=None):
        if pwhash:
            userconfig["pwhash"] = ensure_unicode(pwhash)
        else:
            userconfig["pwhash"] = hash_password(password)
        threadlog.info("setting password for user %r", self.name)

    def delete(self) -> None:
        # delete all projects on the index
        userconfig = self.get()
        for name in list(userconfig.get("indexes", {})):
            stage = self.getstage(name)
            assert stage is not None
            stage.delete()
        # delete the user information itself
        self.key.delete()
        self.parent.delete_user(self.name)

    def validate(self, password: str) -> bool:
        userconfig = self.key.get()
        if not userconfig:
            return False
        pwhash = userconfig.get("pwhash")
        if pwhash is None:
            return False
        salt = userconfig.get("pwsalt")
        valid, newhash = verify_and_update_password_hash(password, pwhash, salt)
        if valid:
            if newhash and self.keyfs.tx.write:
                self.modify(pwsalt=None, pwhash=newhash)
            return True
        return False

    def get(self, credentials=False):
        d = get_mutable_deepcopy(self.key.get())
        if not d:
            return d
        if not credentials:
            for key in list(d):
                if key not in self.visible_keys:
                    del d[key]
        d["username"] = self.name
        return d

    def create_stage(self, index, type="stage", **kwargs):
        return self.parent.create_stage(self, index, type=type, **kwargs)

    @cached_property
    def MirrorStage(self):
        from .mirror import MirrorStage
        return MirrorStage

    def get_index(self, indexname: str) -> BaseStage | None:
        return self.getstage(indexname)

    def _getstage(self, indexname, index_type, ixconfig):
        if index_type == "mirror":
            cls = self.MirrorStage
        else:
            cls = PrivateStage
        customizer_cls = get_stage_customizer_class(self.xom, index_type)
        return cls(
            self.xom,
            username=self.name, index=indexname,
            ixconfig=ixconfig,
            customizer_cls=customizer_cls)

    def getstage(self, indexname: str) -> BaseStage | None:
        return self.parent.getstage(self.name, indexname)

    def getstages(self) -> list[BaseStage]:
        stages = []
        for index in self.get()["indexes"]:
            stage = self.getstage(index)
            assert stage is not None
            stages.append(stage)
        return stages


class InvalidIndexconfig(Exception):
    def __init__(self, messages):
        if isinstance(messages, str):
            messages = [messages]
        self.messages = messages
        Exception.__init__(self, messages)


def get_principals(value):
    principals = set(value)
    if ':AUTHENTICATED:' in principals:
        principals.remove(':AUTHENTICATED:')
        principals.add(Authenticated)
    if ':ANONYMOUS:' in principals:
        principals.remove(':ANONYMOUS:')
        principals.add(Everyone)
    return principals


class BaseStageCustomizer:
    readonly = False

    def __init__(self, stage: BaseStage) -> None:
        self.stage = stage
        self.hooks = self.stage.xom.config.hook

    # get_principals_for_* methods for each of the following permissions:
    # upload, toxresult_upload, index_delete, index_modify,
    # del_entry, del_project, del_verdata
    # also see __acl__ method of BaseStage

    def get_principals_for_pkg_read(self, restrict_modify=None):
        principals = self.hooks.devpiserver_stage_get_principals_for_pkg_read(
            ixconfig=self.stage.ixconfig)
        if principals is None:
            principals = {':ANONYMOUS:'}
        else:
            principals = set(principals)
        # admins should always be able to read the packages
        if restrict_modify is None:
            principals.add("root")
        else:
            principals.update(restrict_modify)
        return principals

    def get_principals_for_upload(self, restrict_modify=None):
        return self.stage.ixconfig.get("acl_upload", [])

    def get_principals_for_toxresult_upload(self, restrict_modify=None):
        return self.stage.ixconfig.get("acl_toxresult_upload", [':ANONYMOUS:'])

    def get_principals_for_index_delete(self, restrict_modify=None):
        if restrict_modify is None:
            modify_principals = set(['root', self.stage.username])
        else:
            modify_principals = restrict_modify
        return modify_principals

    get_principals_for_index_modify = get_principals_for_index_delete

    def get_principals_for_del_entry(self, restrict_modify=None):
        modify_principals = set(self.stage.ixconfig.get("acl_upload", []))
        if restrict_modify is None:
            modify_principals.update(['root', self.stage.username])
        else:
            modify_principals.update(restrict_modify)
        return modify_principals

    get_principals_for_del_project = get_principals_for_del_entry
    get_principals_for_del_verdata = get_principals_for_del_entry

    def get_possible_indexconfig_keys(self):
        """ Returns all possible custom index config keys.

        These are in addition to the existing keys of a regular private index.
        """
        return ()

    def get_default_config_items(self):
        """ Returns a list of defaults as key/value tuples.

        Only applies to new keys, not existing options of a private index.
        """
        return ()

    def normalize_indexconfig_value(self, key, value):
        """ Returns value normalized to the type stored in the database.

            A return value of None is treated as an error.
            Can raise InvalidIndexconfig.
            Will only be called for custom options, not for existing options
            of a private index.
            """

    def validate_config(self, oldconfig, newconfig):
        """ Validates the index config.

            Can raise InvalidIndexconfig."""

    def on_modified(self, request, oldconfig):
        """ Called after index was created or modified via a request.

            Can do further changes in the current transaction.

            Must use request.apifatal method to indicate errors instead
            of raising HTTPException responses.

            Other exceptions will be handled."""

    def get_projects_filter_iter(self, projects):
        """ Called when a list of projects is returned.

            Returns None for no filtering, or an iterator returning
            True for items to keep and False for items to remove."""
        return None

    def get_versions_filter_iter(self, project, versions):
        """ Called when a list of versions is returned.

            Returns None for no filtering, or an iterator returning
            True for items to keep and False for items to remove."""
        return None

    def get_simple_links_filter_iter(self, project, links):
        """ Called when a list of simple links is returned.

            Returns None for no filtering, or an iterator returning
            True for items to keep and False for items to remove.
            The size of the tuples in links might grow, develop defensively."""
        return None


class UnknownCustomizer(BaseStageCustomizer):
    readonly = True

    # prevent uploads and deletions besides complete index removal
    def get_principals_for_index_modify(self, restrict_modify=None):
        return []

    get_principals_for_upload = get_principals_for_index_modify
    get_principals_for_toxresult_upload = get_principals_for_index_modify
    get_principals_for_del_entry = get_principals_for_index_modify
    get_principals_for_del_project = get_principals_for_index_modify
    get_principals_for_del_verdata = get_principals_for_index_modify


@total_ordering
class SimpleLinks:
    __slots__ = ('_links', 'stale')
    _links: list[SimplelinkMeta]
    stale: bool

    def __init__(
        self,
        links: Sequence[JoinedLink] | SimpleLinks,
        *,
        core_metadata: bool = False,
        stale: bool = False,
    ) -> None:
        assert links is not None
        if isinstance(links, SimpleLinks):
            self._links = links._links
            self.stale = links.stale or stale
        else:
            self._links = [
                SimplelinkMeta(x, core_metadata=core_metadata) for x in links
            ]
            self.stale = stale

    def __hash__(self):
        return hash((self._links, self.stale))

    def __iter__(self):
        return self._links.__iter__()

    def __len__(self) -> int:
        return len(self._links)

    def __eq__(self, other):
        if isinstance(other, type(self)):
            other = other._links
        return self._links == other

    def __lt__(self, other):
        if isinstance(other, type(self)):
            other = other._links
        return self._links < other

    def append(self, item):
        self._links.append(item)

    def sort(self, *args, **kw):
        self._links.sort(*args, **kw)

    def __repr__(self) -> str:
        clsname = f"{self.__class__.__module__}.{self.__class__.__name__}"
        content = ', '.join(repr(x) for x in self._links)
        return f"<{clsname} stale={self.stale!r} [{content}]>"


class BaseStage:
    keyfs: KeyFS
    offline: bool

    def __init__(
        self,
        xom: XOM,
        username: str,
        index: str,
        ixconfig: DictViewReadonly[str, Any],
        customizer_cls: type,
    ) -> None:
        self.xom = xom
        self.username = username
        self.index = index
        self.name = username + "/" + index
        self.ixconfig = ixconfig
        self.customizer = customizer_cls(self)
        # the following attributes are per-xom singletons
        self.keyfs = xom.keyfs
        self.filestore = xom.filestore
        self.key_projects = cast("PTypedKey[set[str]]", self.keyfs.PROJNAMES)(
            user=username, index=index
        )

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} {self.name}>"

    @property
    def model(self) -> RootModel:
        return self.xom.model

    @abstractmethod
    def add_project_name(self, project: NormalizedName | str) -> None:
        raise NotImplementedError

    @property
    @abstractmethod
    def no_project_list(self) -> bool:
        raise NotImplementedError

    def get_indexconfig_from_kwargs(self, **kwargs):
        """Normalizes values and validates keys.

        Returns the parts touched by kwargs as dict.
        This is not the complete index configuration."""
        index_type = self.ixconfig['type']
        ixconfig = {}
        # get known keys and validate them
        stage_keys = set(self.get_possible_indexconfig_keys())
        customizer_keys = set(self.customizer.get_possible_indexconfig_keys())
        conflicting = stage_keys.intersection(customizer_keys)
        if conflicting:
            raise ValueError(
                "The stage customizer for '%s' defines keys which conflict "
                "with existing index configuration keys: %s"
                % (index_type, ", ".join(sorted(conflicting))))
        # prevent default values from being removed
        for key, value in self.get_default_config_items():
            if kwargs.get(key) is RemoveValue:
                raise InvalidIndexconfig("Default values can't be removed.")
        # now process any key known by the stage class
        for key in stage_keys:
            if key not in kwargs:
                continue
            value = kwargs.pop(key)
            if value is not RemoveValue:
                value = self.normalize_indexconfig_value(key, value)
                if value is None:
                    raise ValueError(
                        "The key '%s' wasn't processed."
                        % (key))
            ixconfig[key] = value
        # prevent removal of defaults from the customizer class
        for key, value in self.customizer.get_default_config_items():
            if kwargs.get(key) is RemoveValue:
                raise InvalidIndexconfig("Default values can't be removed.")
        # and process any key known by the customizer class
        for key in customizer_keys:
            if key not in kwargs:
                continue
            value = kwargs.pop(key)
            if value is not RemoveValue:
                value = self.customizer.normalize_indexconfig_value(key, value)
                if value is None:
                    raise ValueError(
                        "The key '%s' wasn't processed."
                        % (key))
            ixconfig[key] = value
        # lastly we get additional default from the hook
        hooks = self.xom.config.hook
        for defaults in hooks.devpiserver_indexconfig_defaults(index_type=index_type):
            conflicting = stage_keys.intersection(defaults)
            if conflicting:
                raise ValueError(
                    "A plugin returned the following keys which conflict with "
                    "existing index configuration keys for '%s': %s"
                    % (index_type, ", ".join(sorted(conflicting))))
            for key, value in defaults.items():
                new_value = kwargs.pop(key, value)
                if new_value is not RemoveValue:
                    if isinstance(value, bool):
                        new_value = ensure_boolean(new_value)
                    elif isinstance(value, ACLList):
                        new_value = ensure_acl_list(new_value)
                    elif isinstance(value, (list, tuple, set)):
                        new_value = ensure_list(new_value)
                ixconfig.setdefault(key, new_value)
        # XXX backward compatibility for old exports where these could appear
        # on mirror indexes
        # and pypi_whitelist also still needs to be here for existing dbs
        # which didn't have an export/import cycle
        for key in ("bases", "acl_upload", "mirror_whitelist", "pypi_whitelist"):
            kwargs.pop(key, None)
        # remove obsolete pypi_whitelist setting if it exists in original config
        if "pypi_whitelist" in self.ixconfig:
            kwargs["pypi_whitelist"] = RemoveValue
        for key, value in list(kwargs.items()):
            if value is RemoveValue:
                ixconfig[key] = kwargs.pop(key)
        ixconfig["type"] = index_type
        return (ixconfig, kwargs)

    @abstractmethod
    def get_default_config_items(self) -> Sequence[tuple[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def get_possible_indexconfig_keys(self) -> Sequence:
        raise NotImplementedError

    @abstractmethod
    def get_versiondata_perstage(self, project, version, readonly=None):
        raise NotImplementedError

    @abstractmethod
    def list_projects_perstage(
        self,
    ) -> dict[str, NormalizedName | str] | SetViewReadonly[str]:
        raise NotImplementedError

    @abstractmethod
    def has_project_perstage(self, project: NormalizedName | str) -> bool | Unknown:
        raise NotImplementedError

    @abstractmethod
    def normalize_indexconfig_value(self, key: str, value: Any) -> Any:
        raise NotImplementedError

    @cached_property
    def user(self):
        # only few methods need the user object.
        return self.model.get_user(self.username)

    def get(self):
        userconfig = self.user.get()
        return userconfig.get("indexes", {}).get(self.index)

    def delete(self) -> None:
        self.model.delete_stage(self.username, self.index)

    def key_projsimplelinks(self, project: str) -> TypedKey[dict]:
        return cast("PTypedKey[dict]", self.keyfs.PROJSIMPLELINKS)(
            user=self.username, index=self.index, project=normalize_name(project)
        )

    def get_releaselinks(self, project):
        # compatibility access method used by devpi-web and tests
        project = normalize_name(project)
        try:
            return [self._make_elink(project, link_info)
                    for link_info in self.get_simplelinks(project)]
        except self.UpstreamNotFoundError:
            return []

    def get_releaselinks_perstage(self, project: NormalizedName | str) -> list[ELink]:
        # compatibility access method for devpi-findlinks and possibly other plugins
        project = normalize_name(project)
        return [self._make_elink(project, link_info)
                for link_info in self.get_simplelinks_perstage(project)]

    def _make_elink(self, project, link_meta):
        return ELink(
            self.filestore,
            dict(
                entrypath=link_meta.path,
                hash_spec=link_meta.hash_spec,
                hashes=link_meta.hashes,
                require_python=link_meta.require_python,
                yanked=link_meta.yanked,
            ),
            project,
            link_meta.version,
        )

    def get_linkstore_perstage(self, name, version, readonly=None):
        if readonly is None:
            readonly = True
        else:
            warnings.warn(
                "The 'readonly' argument is deprecated. "
                "Use 'get_mutable_linkstore_perstage' instead.",
                DeprecationWarning,
                stacklevel=2,
            )
        if self.customizer.readonly and not readonly:
            threadlog.warn("index is marked read only")
        if readonly:
            return LinkStore(self, name, version)
        return MutableLinkStore(self, name, version)

    def get_mutable_linkstore_perstage(self, name, version):
        if self.customizer.readonly:
            threadlog.warn("index is marked read only")
        return MutableLinkStore(self, name, version)

    def get_link_from_entrypath(self, entrypath):
        relpath = entrypath.rsplit("#", 1)[0]
        entry = self.xom.filestore.get_file_entry(relpath)
        if entry is None or entry.project is None:
            return None
        linkstore = self.get_linkstore_perstage(entry.project,
                                                entry.version)
        links = linkstore.get_links(entrypath=entrypath)
        assert len(links) < 2
        return links[0] if links else None

    @abstractmethod
    def get_simplelinks_perstage(self, project: NormalizedName | str) -> SimpleLinks:
        raise NotImplementedError

    def store_toxresult(
        self,
        link: ELink,
        content_or_file: ContentOrFile,
        *,
        filename: str | None = None,
        hashes: Digests | None = None,
        last_modified: str | None = None,
    ) -> ELink:
        if self.customizer.readonly:
            raise ReadonlyIndex("index is marked read only")
        assert not isinstance(content_or_file, dict)
        linkstore = self.get_mutable_linkstore_perstage(link.project, link.version)
        return linkstore.new_reflink(
            rel=Rel.ToxResult,
            content_or_file=content_or_file,
            for_entrypath=link,
            filename=filename,
            hashes=hashes,
            last_modified=last_modified,
        )

    def get_toxresults(self, link):
        l = []
        linkstore = self.get_linkstore_perstage(link.project, link.version)
        for reflink in linkstore.get_links(rel=Rel.ToxResult, for_entrypath=link):
            with reflink.entry.file_open_read() as f:
                l.append(json.load(f))
        return l

    def filter_versions(self, project, versions):
        iterator = self.customizer.get_versions_filter_iter(project, versions)
        if iterator is None:
            return versions
        return frozenset(apply_filter_iter(versions, iterator))

    def list_versions(self, project):
        assert isinstance(project, str), "project %r not text" % project
        versions = set()
        for stage, res in self.op_sro_check_mirror_whitelist(
                "list_versions_perstage", project=project):
            versions.update(res)
        return self.filter_versions(project, versions)

    @abstractmethod
    def list_versions_perstage(self, project: str) -> set:
        raise NotImplementedError

    def get_latest_version(self, name, stable=False):
        return get_latest_version(
            self.filter_versions(
                name, self.list_versions(name)),
            stable=stable)

    def get_latest_version_perstage(self, name, stable=False):
        return get_latest_version(
            self.filter_versions(
                name, self.list_versions_perstage(name)),
            stable=stable)

    def get_versiondata(self, project, version):
        assert isinstance(project, str), "project %r not text" % project
        result: dict[str, Any] = {}
        if not self.filter_versions(project, [version]):
            return result
        for stage, res in self.op_sro_check_mirror_whitelist(
                "get_versiondata_perstage",
                project=project, version=version):
            if res:
                if not result:
                    result.update(res)
                else:
                    l = result.setdefault("+shadowing", [])
                    l.append(res)
        return result

    def get_simplelinks(self, project, sorted_links=True):
        """ Return list of (key, href) tuples where "href" is a path
        to a file entry with "#" appended hash-specs or egg-ids
        and "key" is usually the basename of the link or else
        the egg-ID if the link points to an egg.
        """
        all_links = self.SimpleLinks([])
        seen = set()

        try:
            for stage, res in self.op_sro_check_mirror_whitelist(
                    "get_simplelinks_perstage", project=project):
                if res is not None:
                    res = self.SimpleLinks(res)
                    all_links.stale = all_links.stale or res.stale
                iterator = self.customizer.get_simple_links_filter_iter(project, res)
                if iterator is not None:
                    res = apply_filter_iter(res, iterator)
                for link_info in res:
                    key = link_info.key
                    if key not in seen:
                        seen.add(key)
                        all_links.append(link_info)
        except self.UpstreamNotFoundError:
            return self.SimpleLinks([])

        if sorted_links:
            all_links.sort(reverse=True)
        return all_links

    def get_whitelist_inheritance(self):
        return self.ixconfig.get("mirror_whitelist_inheritance", "union")

    def get_mirror_whitelist_info(self, project):
        project = ensure_unicode(project)
        private_hit = whitelisted = False
        whitelist_inheritance = self.get_whitelist_inheritance()
        whitelist = None
        for stage in self.sro():
            if stage.ixconfig["type"] == "mirror":
                if private_hit and not whitelisted:
                    # don't check the mirror for private packages
                    return dict(
                        has_mirror_base=unknown, blocked_by_mirror_whitelist=stage.name
                    )
                in_index = stage.has_project_perstage(project)
                if in_index is unknown:
                    return dict(
                        has_mirror_base=unknown, blocked_by_mirror_whitelist=None
                    )
                has_mirror_base = in_index and (not private_hit or whitelisted)
                blocked_by_mirror_whitelist = in_index and private_hit and not whitelisted
                return dict(
                    has_mirror_base=has_mirror_base,
                    blocked_by_mirror_whitelist=stage.name if blocked_by_mirror_whitelist else None)
            else:
                in_index = stage.has_project_perstage(project)
            private_hit = private_hit or in_index
            stage_whitelist = set(
                stage.ixconfig.get("mirror_whitelist", set()))
            if whitelist is None:
                whitelist = stage_whitelist
            elif whitelist_inheritance == "union":
                whitelist = whitelist.union(stage_whitelist)
            elif whitelist_inheritance == "intersection":
                whitelist = whitelist.intersection(stage_whitelist)
            else:
                raise RuntimeError(
                    "Unknown whitelist_inheritance setting '%s'"
                    % whitelist_inheritance)
            if whitelisted or whitelist.intersection(('*', project)):
                whitelisted = True
        return dict(
            has_mirror_base=False,
            blocked_by_mirror_whitelist=None)

    def has_mirror_base(self, project):
        return self.get_mirror_whitelist_info(project)['has_mirror_base']

    def filter_projects(self, projects):
        iterator = self.customizer.get_projects_filter_iter(projects)
        if iterator is None:
            return projects
        return frozenset(apply_filter_iter(projects, iterator))

    def has_project(self, project):
        if not self.filter_projects([project]):
            return False
        for stage, res in self.op_sro("has_project_perstage", project=project):
            if res is unknown:
                return res
            if res:
                return True
        return False

    def list_projects(self):
        result = []
        for stage, projects in self.op_sro("list_projects_perstage"):
            result.append((
                stage,
                self.filter_projects(projects)))
        return result

    def _modify(self, **kw):
        if 'type' in kw and self.ixconfig["type"] != kw['type']:
            raise InvalidIndexconfig(
                ["the 'type' of an index can't be changed"])
        kw.pop('type', None)
        kw.pop("projects", None)  # we never modify this from the outside
        keep_unknown = kw.pop("_keep_unknown", False)
        (ixconfig, unknown) = self.get_indexconfig_from_kwargs(**kw)
        if unknown:
            if keep_unknown:
                # used to import data when plugins aren't installed anymore
                ixconfig.update(unknown)
            else:
                raise InvalidIndexconfig(
                    ["indexconfig got unexpected keyword arguments: %s"
                     % ", ".join("%s=%s" % x for x in unknown.items())])
        # modify user/indexconfig
        with self.user.key.update() as userconfig:
            oldconfig = dict(self.ixconfig)
            newconfig = userconfig["indexes"].setdefault(self.index, {})
            for key, value in list(ixconfig.items()):
                if value is RemoveValue:
                    newconfig.pop(key, None)
                    ixconfig.pop(key)
            newconfig.update(ixconfig)
            self.customizer.validate_config(oldconfig, newconfig)
            self.ixconfig = newconfig
            return newconfig

    def modify(self, index=None, **kw):
        newconfig = self._modify(**kw)
        threadlog.info("modified index %s: %s", self.name, newconfig)
        return newconfig

    def op_sro(self, opname, **kw):
        if "project" in kw:
            project = normalize_name(kw["project"])
            if not self.filter_projects([project]):
                return
        for stage in self.sro():
            yield stage, getattr(stage, opname)(**kw)

    def op_sro_check_mirror_whitelist(self, opname, **kw):
        project = normalize_name(kw["project"])
        if not self.filter_projects([project]):
            return
        whitelisted: BaseStage | Literal[False] = False
        private_hit: BaseStage | bool = whitelisted
        # the default value if the setting is missing is the old behaviour,
        # so existing indexes work as before
        whitelist_inheritance = self.get_whitelist_inheritance()
        whitelist = None
        for stage in self.sro():
            if stage.ixconfig["type"] == "mirror":
                if private_hit:
                    if not whitelisted:
                        threadlog.debug("%s: private package %r not whitelisted, "
                                        "ignoring %s", opname, project, stage.name)
                        continue
                    threadlog.debug("private package %r whitelisted at stage %s",
                                    project, whitelisted.name)
            else:
                stage_whitelist = set(
                    stage.ixconfig.get("mirror_whitelist", set()))
                if whitelist is None:
                    whitelist = stage_whitelist
                elif whitelist_inheritance == "union":
                    whitelist = whitelist.union(stage_whitelist)
                elif whitelist_inheritance == "intersection":
                    whitelist = whitelist.intersection(stage_whitelist)
                else:
                    raise RuntimeError(
                        "Unknown whitelist_inheritance setting '%s'"
                        % whitelist_inheritance)
                if whitelist.intersection(('*', project)):
                    whitelisted = stage
                elif stage.has_project_perstage(project):
                    private_hit = True

            try:
                exists = stage.has_project_perstage(project)
                if not private_hit and exists is unknown and stage.no_project_list:
                    # direct fetching is allowed
                    pass
                elif not exists:
                    continue
                res = getattr(stage, opname)(**kw)
                yield stage, res
            except self.UpstreamError as exc:
                # If we are currently checking ourself raise the error, it is fatal
                if stage is self:
                    raise
                threadlog.warn('Failed to check mirror whitelist. Assume it does not exist (%s)', exc)

    def sro(self):
        """ return stage resolution order. """
        todo = [self]
        todo_mirrors = []
        seen = set()
        devpiserver_sro_skip = self.xom.config.hook.devpiserver_sro_skip
        while todo:
            stage = todo.pop(0)
            yield stage
            seen.add(stage.name)
            for base in stage.ixconfig.get("bases", ()):
                if base in seen:
                    continue
                current_stage = self.model.getstage(base)
                if current_stage is None:
                    threadlog.warn(
                        "Index %s refers to non-existing base %s.",
                        self.name, base)
                    continue
                if devpiserver_sro_skip(stage=self, base_stage=current_stage):
                    threadlog.warn(
                        "Index %s base %s excluded via devpiserver_sro_skip.",
                        self.name, base)
                    continue
                if current_stage.ixconfig['type'] == 'mirror':
                    todo_mirrors.append(current_stage)
                    # mirrors are processed last,
                    # but we need to prevent duplicates
                    seen.add(base)
                else:
                    todo.append(current_stage)
        for stage in todo_mirrors:
            yield stage

    def __acl__(self):
        permissions = (
            Permission.PkgRead,
            Permission.ToxresultUpload,
            Permission.Upload,
            Permission.IndexDelete,
            Permission.IndexModify,
            Permission.DelEntry,
            Permission.DelProject,
            Permission.DelVerdata,
        )
        restrict_modify = self.xom.config.restrict_modify
        acl = []
        for permission in permissions:
            method_name = 'get_principals_for_%s' % permission
            method = getattr(self.customizer, method_name, None)
            if not callable(method) and permission == Permission.Upload:
                method = getattr(
                    self.customizer, 'get_principals_for_pypi_submit', None)
                if callable(method):
                    warnings.warn(
                        "The 'get_principals_for_pypi_submit' method is deprecated, "
                        "you should use 'get_principals_for_upload'. "
                        "If you want to support older devpi-server versions, add an alias.",
                        DeprecationWarning,
                        stacklevel=1,
                    )
            if not callable(method):
                msg = f"The attribute {method_name} with value {method!r} of {self.customizer!r} is not callable."
                raise AttributeError(msg)  # noqa: TRY004
            for principal in get_principals(method(restrict_modify=restrict_modify)):
                acl.append((Allow, principal, permission))
                if permission == Permission.Upload:
                    # add pypi_submit alias for BBB
                    acl.append((Allow, principal, Permission.PyPISubmit))
        return acl

    InvalidIndex = InvalidIndex
    InvalidIndexconfig = InvalidIndexconfig
    InvalidUser = InvalidUser
    NotFound = NotFound
    UpstreamError = UpstreamError
    UpstreamNotFoundError = UpstreamNotFoundError
    UpstreamNotModified = UpstreamNotModified
    MissesRegistration = MissesRegistration
    MissesVersion = MissesVersion
    NonVolatile = NonVolatile
    SimpleLinks = SimpleLinks


class PrivateStage(BaseStage):
    metadata_keys = (
        "name",
        "version",
        # additional meta-data
        "metadata_version",
        "summary",
        "home_page",
        "author",
        "author_email",
        "maintainer",
        "maintainer_email",
        "license",
        "description",
        "keywords",
        "platform",
        "classifiers",
        "download_url",
        "supported_platform",
        "comment",
        # PEP 314
        "provides",
        "requires",
        "obsoletes",
        # Metadata 1.2
        "project_urls",
        "provides_dist",
        "obsoletes_dist",
        "requires_dist",
        "requires_external",
        "requires_python",
        # Metadata 2.1
        "description_content_type",
        "provides_extras",
        # Metadata 2.2
        "dynamic",
        # Metadata 2.4
        "license_expression",
        "license_file",
    )
    metadata_list_fields = (
        "platform",
        "classifiers",
        "supported_platform",
        # PEP 314
        "provides",
        "requires",
        "obsoletes",
        # Metadata 1.2
        "project_urls",
        "provides_dist",
        "obsoletes_dist",
        "requires_dist",
        "requires_external",
        # Metadata 2.1
        "provides_extras",
        # Metadata 2.2
        "dynamic",
        # Metadata 2.4
        "license_file",
    )

    use_external_url = False

    def __init__(
        self,
        xom: XOM,
        username: str,
        index: str,
        ixconfig: DictViewReadonly[str, Any],
        customizer_cls: type,
    ) -> None:
        super().__init__(xom, username, index, ixconfig, customizer_cls)
        self.httpget = xom.httpget
        self.async_httpget = xom.async_httpget
        self.http = xom.http

    @property
    def no_project_list(self) -> Literal[False]:
        return False

    def get_possible_indexconfig_keys(self):
        return tuple(dict(self.get_default_config_items())) + (
            "custom_data", "description", "title")

    def get_default_config_items(self):
        return [
            ("volatile", True),
            ("acl_upload", [self.username]),
            ("acl_toxresult_upload", [":ANONYMOUS:"]),
            ("bases", ()),
            ("mirror_whitelist", []),
            ("mirror_whitelist_inheritance", "intersection")]

    def normalize_indexconfig_value(self, key, value):
        if key == "volatile":
            return ensure_boolean(value)
        if key == "bases":
            return normalize_bases(
                self.xom.model, ensure_list(value))
        if key == "acl_upload":
            return ensure_acl_list(value)
        if key == "acl_toxresult_upload":
            return ensure_acl_list(value)
        if key == "mirror_whitelist":
            return [
                normalize_whitelist_name(x)
                for x in ensure_list(value)]
        if key == "mirror_whitelist_inheritance":
            value = value.lower()
            if value not in ("intersection", "union"):
                raise InvalidIndexconfig(
                    "Unknown value '%s' for mirror_whitelist_inheritance, "
                    "must be 'intersection' or 'union'." % value)
            return value
        if key in ("custom_data", "description", "title"):
            return value

    def delete(self) -> None:
        # delete all projects on this index
        for name in self.list_projects_perstage():
            self.del_project(name)
        BaseStage.delete(self)

    #
    # registering project and version metadata
    #

    def set_versiondata(self, metadata):
        """ register metadata.  Raises ValueError in case of metadata
        errors. """
        if self.customizer.readonly:
            raise ReadonlyIndex("index is marked read only")
        # use a copy, as validate_metadata actually removes metadata_version
        validate_metadata(dict(metadata))
        self._set_versiondata(metadata)

    def key_projversions(self, project: NormalizedName | str) -> TypedKey[set]:
        return cast("PTypedKey[set]", self.keyfs.PROJVERSIONS)(
            user=self.username,
            index=self.index,
            project=normalize_name(project),
        )

    def key_projversion(
        self, project: NormalizedName | str, version: VersionStr
    ) -> TypedKey[dict]:
        if not isinstance(version, VersionStr):
            raise TypeError("The 'version' argument needs to be a VersionStr.")
        return cast("PTypedKey[dict]", self.keyfs.PROJVERSION)(
            user=self.username,
            index=self.index,
            project=normalize_name(project),
            version=version,
        )

    def _set_versiondata(self, metadata):
        project = normalize_name(metadata["name"])
        version = VersionStr(metadata["version"])
        key_projversion = self.key_projversion(project, version)
        with key_projversion.update() as versiondata:
            versiondata.update(metadata)
        threadlog.info("set_metadata %s-%s", project, version)
        versions = self.key_projversions(project).get_mutable()
        if version not in versions:
            versions.add(str(version))
            self.key_projversions(project).set(versions)
        self.add_project_name(project)

    def add_project_name(self, project: NormalizedName | str) -> None:
        project = normalize_name(project)
        projects = self.key_projects.get_mutable()
        if project not in projects:
            if self.customizer.readonly:
                raise ReadonlyIndex("index is marked read only")
            projects.add(project)
            self.key_projects.set(projects)

    def del_project(self, project: NormalizedName | str) -> None:
        project = normalize_name(project)
        for version in list(self.key_projversions(project).get()):
            self.del_versiondata(project, version, cleanup=False)
        self._regen_simplelinks(project)
        with self.key_projects.update() as projects:
            projects.remove(project)
        threadlog.info("deleting project %s", project)
        self.key_projversions(project).delete()
        self.key_projsimplelinks(project).delete()

    def del_versiondata(
        self,
        project: NormalizedName | str,
        version: VersionStr | str,
        cleanup: bool = True,  # noqa: ARG002,FBT001,FBT002
    ) -> None:
        project = normalize_name(project)
        version = VersionStr(version)
        if not self.has_project_perstage(project):
            raise self.NotFound("project %r not found on stage %r" %
                                (project, self.name))
        versions = self.key_projversions(project).get_mutable()
        if version not in versions:
            raise self.NotFound("version %r of project %r not found on stage %r" %
                                (version, project, self.name))
        linkstore = self.get_mutable_linkstore_perstage(project, version)
        linkstore.remove_links()
        versions.remove(version)
        self.key_projversion(project, version).delete()
        self.key_projversions(project).set(versions)
        if cleanup:
            self._regen_simplelinks(project)
            if not versions:
                self.del_project(project)

    def del_entry(self, entry, cleanup=True):
        # we need to store project and version for use in cleanup part below
        project = entry.project
        version = entry.version
        linkstore = self.get_mutable_linkstore_perstage(project, version)
        linkstore.remove_links(basename=entry.basename)
        entry.delete()
        if cleanup:
            if not linkstore.get_links():
                self.del_versiondata(project, version)
            self._regen_simplelinks(project)

    def list_versions_perstage(self, project):
        return self.key_projversions(project).get()

    def get_last_project_change_serial_perstage(self, project, at_serial=None):  # noqa: PLR0911
        project = normalize_name(project)
        tx = self.keyfs.tx
        if at_serial is None:
            at_serial = tx.at_serial
        projects_info = tx.get_last_serial_and_value_at(
            self.key_projects,
            at_serial,
            raise_on_error=False,
        )
        if projects_info is None:
            # never existed
            return -1
        (last_serial, projects) = projects_info
        if projects is None:
            # the whole index was deleted
            return -1
        assert isinstance(projects, SetViewReadonly)
        versions_info = tx.get_last_serial_and_value_at(
            self.key_projversions(project),
            at_serial,
            raise_on_error=False,
        )
        if versions_info is None:
            if project in projects:
                # no versions ever existed, but the project is known
                return last_serial
            # the project never existed or was deleted and didn't have versions
            return -1
        (last_serial, versions) = versions_info
        if versions is None:
            # was deleted
            return last_serial
        version_info = tx.get_last_serial_and_value_at(
            self.key_projversion(project, VersionStr(get_latest_version(versions))),
            at_serial,
            raise_on_error=False,
        )
        if version_info is None:
            # never existed
            return -1
        (version_serial, _version) = version_info
        return max(last_serial, version_serial)

    def get_versiondata_perstage(self, project, version, readonly=None):
        if readonly is None:
            readonly = True
        else:
            warnings.warn(
                "The 'readonly' argument is deprecated. "
                "Use the 'get_mutable_deepcopy' function on the result instead.",
                DeprecationWarning,
                stacklevel=2,
            )
        project = normalize_name(project)
        version = VersionStr(version)
        result = self.key_projversion(project, version).get()
        if not readonly:
            return get_mutable_deepcopy(result)
        return result

    def get_simplelinks_perstage(self, project: NormalizedName | str) -> SimpleLinks:
        data = self.key_projsimplelinks(project).get()
        links = cast("LinksList", data.get("links", []))
        requires_python = cast("RequiresPythonList", data.get("requires_python", []))
        yanked: YankedList = []  # PEP 592 isn't supported for private stages yet
        return self.SimpleLinks(
            join_links_data(links, requires_python, yanked), core_metadata=True
        )

    def _regen_simplelinks(self, project_input):
        project = normalize_name(project_input)
        links: list = []
        requires_python = []
        for version in self.list_versions_perstage(project):
            linkstore = self.get_linkstore_perstage(project, version)
            releases = linkstore.get_links(Rel.ReleaseFile)
            links.extend(map(make_key_and_href, releases))
            require_python = self.get_versiondata_perstage(project,
                    version).get('requires_python')
            requires_python.extend([require_python] * len(releases))
        data_dict = {u"links":links, u"requires_python":requires_python}
        self.key_projsimplelinks(project).set(data_dict)

    def list_projects_perstage(
        self,
    ) -> dict[str, NormalizedName | str] | SetViewReadonly[str]:
        return self.key_projects.get()

    def has_project_perstage(self, project: NormalizedName | str) -> bool | Unknown:
        return normalize_name(project) in self.list_projects_perstage()

    def store_releasefile(
        self,
        project: NormalizedName | str,
        version: str,
        filename: str,
        content_or_file: ContentOrFile,
        *,
        hashes: Digests | None = None,
        last_modified: str | None = None,
    ) -> ELink:
        if self.customizer.readonly:
            raise ReadonlyIndex("index is marked read only")
        project = normalize_name(project)
        filename = ensure_unicode(filename)
        if not self.get_versiondata_perstage(project, version):
            # There's a chance the version was guessed from the
            # filename, which might have swapped dashes to underscores
            if '_' in version:
                version = version.replace('_', '-')
                if not self.get_versiondata_perstage(project, version):
                    raise MissesRegistration("%s-%s", project, version)
            else:
                raise MissesRegistration("%s-%s", project, version)
        linkstore = self.get_mutable_linkstore_perstage(project, version)
        link = linkstore.create_linked_entry(
            rel=Rel.ReleaseFile,
            basename=filename,
            content_or_file=content_or_file,
            hashes=hashes,
            last_modified=last_modified,
        )
        self._regen_simplelinks(project)
        return link

    def store_doczip(
        self,
        project: NormalizedName | str,
        version: str,
        content_or_file: ContentOrFile,
        *,
        hashes: Digests | None = None,
        last_modified: str | None = None,
    ) -> ELink:
        if self.customizer.readonly:
            raise ReadonlyIndex("index is marked read only")
        project = normalize_name(project)
        if not version:
            version = self.get_latest_version_perstage(project)
            if not version:
                raise MissesVersion(
                    "doczip has no version and '%s' has no releases to "
                    "derive one from", project)
            threadlog.info("store_doczip: derived version of %s is %s",
                           project, version)
        basename = "%s-%s.doc.zip" % (project, version)
        if not self.get_versiondata_perstage(project, version):
            self.set_versiondata({'name': project, 'version': version})
        linkstore = self.get_mutable_linkstore_perstage(project, version)
        return linkstore.create_linked_entry(
            rel=Rel.DocZip,
            basename=basename,
            content_or_file=content_or_file,
            hashes=hashes,
            last_modified=last_modified,
        )

    def get_doczip_link(self, project, version):
        """ get link of documentation zip or None if no docs exists. """
        linkstore = self.get_linkstore_perstage(project, version)
        links = linkstore.get_links(rel=Rel.DocZip)
        if len(links) > 1:
            threadlog.warning(
                "Multiple documentation files for %s-%s, returning newest",
                project, version)
        return links[-1] if links else None

    def get_doczip_entry(self, project, version):
        """ get entry of documentation zip or None if no docs exists. """
        link = self.get_doczip_link(project, version)
        return link.entry if link else None

    def get_doczip(self, project, version):
        """ get documentation zip content or None if no docs exists. """
        link = self.get_doczip_link(project, version)
        return link.entry.file_get_content() if link else None

    def get_last_change_serial_perstage(self, at_serial=None):
        tx = self.keyfs.tx
        if at_serial is None:
            at_serial = tx.at_serial
        try:
            (last_serial, projects) = tx.get_last_serial_and_value_at(
                self.key_projects, at_serial)
        except KeyError:
            last_serial = -1
            projects = SetViewReadonly(set())
        if last_serial >= at_serial:
            return last_serial
        assert isinstance(projects, SetViewReadonly)
        for project in projects:
            (versions_serial, versions) = tx.get_last_serial_and_value_at(
                self.key_projversions(project), at_serial)
            last_serial = max(last_serial, versions_serial)
            if last_serial >= at_serial:
                return last_serial
            assert isinstance(versions, SetViewReadonly)
            for version in versions:
                (version_serial, _version_value) = tx.get_last_serial_and_value_at(
                    self.key_projversion(project, VersionStr(version)), at_serial
                )
                last_serial = max(last_serial, version_serial)
                if last_serial >= at_serial:
                    return last_serial
        # no project uploaded yet
        user_key = self.user.key
        (user_serial, user_config) = tx.get_last_serial_and_value_at(
            user_key, at_serial)
        assert isinstance(user_config, DictViewReadonly)
        try:
            indexes = user_config["indexes"]
            assert isinstance(indexes, DictViewReadonly)
            current_index_config = indexes[self.index]
        except KeyError:
            raise KeyError("The index '%s' was not committed yet." % self.index)
        # if any project is newer than the user config, we are done
        if last_serial >= user_serial:
            return last_serial
        relpath = user_key.relpath
        for serial, user_config in tx.iter_serial_and_value_backwards(relpath, user_serial):
            if user_serial < last_serial:
                break
            index_config = get_mutable_deepcopy(
                user_config["indexes"].get(self.index, {}))
            if current_index_config == index_config:
                user_serial = serial
                continue
            last_serial = user_serial
            break
        return last_serial

    # BBB old name for backward compatibility, remove with 6.0.0
    def get_last_change_serial(self, at_serial=None):
        warnings.warn(
            "The get_last_change_serial method is deprecated, "
            "use get_last_change_serial_perstage instead",
            DeprecationWarning,
            stacklevel=2)
        return self.get_last_change_serial_perstage(at_serial=at_serial)


class StageCustomizer(BaseStageCustomizer):
    pass


@hookimpl
def devpiserver_get_stage_customizer_classes():
    # prevent plugins from installing their own under the reserved names
    return [
        ("stage", StageCustomizer)]


def linkdictprop(name, default=notset):
    def fget(self):
        try:
            return self.linkdict[name]
        except KeyError:
            if default is notset:
                raise AttributeError(name)
            return default

    return property(fget)


class ELink:
    """ model Link using entrypathes for referencing. """

    __slots__ = ("_basename", "_entry", "filestore", "linkdict", "project", "version")

    _log = linkdictprop("_log")
    relpath = linkdictprop("entrypath")
    for_entrypath = linkdictprop("for_entrypath", default=None)
    _hash_spec = linkdictprop("hash_spec", default="")
    _hashes = linkdictprop("hashes", default=None)
    rel = linkdictprop("rel", default=None)
    require_python = linkdictprop("require_python")
    yanked = linkdictprop("yanked")

    def __init__(self, filestore, linkdict, project, version):
        self._entry = notset
        self.filestore = filestore
        self.linkdict = linkdict
        if self.for_entrypath is not None:
            assert "#" not in self.for_entrypath
        self.project = project
        self.version = version

    @property
    def index(self):
        return self.entry.index

    @property
    def user(self):
        return self.entry.user

    @property
    def best_available_hash_type(self):
        return self.hashes.best_available_type

    @property
    def best_available_hash_spec(self):
        return self.hashes.best_available_spec

    @property
    def best_available_hash_value(self):
        return self.hashes.best_available_value

    @property
    def hashes(self):
        digests = Digests() if self._hashes is None else Digests(self._hashes)
        if hash_spec := self._hash_spec:
            (hash_algo, hash_value) = parse_hash_spec(hash_spec)
            hash_type = hash_algo().name
            if digests.get(hash_type, notset) != hash_value:
                # the stored hash_spec takes precedence,
                # because there may have been a downgrade with content change
                # we also need to get rid of other hash types in that case
                return Digests.from_spec(self._hash_spec)
        return digests

    @property
    def hash_spec(self):
        warnings.warn(
            "The hash_spec property is deprecated, "
            "use best_available_hash_spec instead",
            DeprecationWarning,
            stacklevel=2)
        return self.hashes.best_available_spec

    @property
    def hash_value(self):
        warnings.warn(
            "The hash_value property is deprecated, "
            "use best_available_hash_value instead",
            DeprecationWarning,
            stacklevel=2)
        return self.hashes.best_available_value

    @property
    def hash_type(self):
        warnings.warn(
            "The hash_type property is deprecated, "
            "use best_available_hash_type instead",
            DeprecationWarning,
            stacklevel=2)
        return self.hashes.best_available_type

    @property
    def basename(self):
        _basename = getattr(self, "_basename", None)
        if _basename is None:
            _basename = self._basename = Path(self.relpath).name
        return _basename

    @property
    def entrypath(self):
        entrypath = self.relpath
        hash_spec = self.best_available_hash_spec
        if hash_spec:
            return f"{entrypath}#{hash_spec}"
        return entrypath

    def matches_checksum(self, content_or_file):
        warnings.warn(
            "The 'matches_checksum' method is deprecated. "
            "Use 'matches_hashes' instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        hash_algo, hash_value = parse_hash_spec(self._hash_spec)
        if not hash_algo:
            return True
        return get_hash_spec(
            content_or_file, hash_algo().name) == self._hash_spec

    def matches_hashes(self, hashes):
        return self.hashes == hashes

    def __repr__(self) -> str:
        return "<ELink rel=%r entrypath=%r>" % (self.rel, self.entrypath)

    @property
    def entry(self) -> FileEntry:
        entry = self._entry
        if isinstance(entry, NotSet):
            entry = self.filestore.get_file_entry(self.relpath)
            assert entry is not None
            self._entry = entry
        return entry

    def add_log(self, what, who, **kw):
        log = {"what": what, "who": who, "when": gmtime()[:6]} | kw
        self._log.append(log | dict(when=tuple(log["when"])))

    def add_logs(self, logs):
        for log in logs:
            self.add_log(
                log["what"],
                log["who"],
                **{k: v for k, v in log.items() if k not in ("what", "who")},
            )

    def get_logs(self):
        return list(getattr(self, '_log', []))


class LinkStore:
    filestore: FileStore

    def __init__(self, stage, project, version):
        self.stage = stage
        self.filestore = stage.filestore
        self.project = normalize_name(project)
        self.version = version
        self.verdata = stage.get_versiondata_perstage(self.project, version)
        if not self.verdata:
            raise MissesRegistration(
                "%s-%s on stage %s at %s",
                project, version, stage.name, stage.keyfs.tx.at_serial)

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} {self.project} {self.stage.name} {self.version}>"

    @property
    def metadata(self):
        return {
            k: v
            for k, v in get_mutable_deepcopy(self.verdata).items()
            if not k.startswith("+")}

    def get_file_entry(self, relpath: RelPath) -> FileEntry | None:
        return self.filestore.get_file_entry(relpath)

    def create_linked_entry(
        self,
        rel: Rel,
        basename: str,
        content_or_file: ContentOrFile,
        *,
        hashes: Digests | None = None,
        last_modified: str | None = None,
    ) -> ELink:
        overwrite = None
        for link in self.get_links(rel=rel, basename=basename):
            if not self.stage.ixconfig.get("volatile"):
                exc = NonVolatile("rel=%s basename=%s on stage %s" % (
                    rel, basename, self.stage.name))
                exc.link = link
                raise exc
            assert overwrite is None
            overwrite = sum(x.get('count', 0)
                            for x in link.get_logs() if x.get('what') == 'overwrite')
        self.remove_links(rel=rel, basename=basename)
        file_entry = self._create_file_entry(basename, content_or_file, hashes=hashes)
        if last_modified is not None:
            file_entry.last_modified = last_modified
        link = self._add_link_to_file_entry(rel, file_entry)
        if overwrite is not None:
            link.add_log('overwrite', None, count=overwrite + 1)
        return link

    def new_reflink(
        self,
        rel: Rel,
        content_or_file: ContentOrFile,
        for_entrypath: ELink | str | None,
        *,
        filename: str | None = None,
        hashes: Digests | None = None,
        last_modified: str | None = None,
    ) -> ELink:
        if isinstance(for_entrypath, ELink):
            for_entrypath = for_entrypath.relpath
        elif for_entrypath is not None:
            assert "#" not in for_entrypath
        links = self.get_links(entrypath=for_entrypath)
        assert len(links) == 1, f"need exactly one reference, got {links}"
        base_entry = links[0].entry
        if filename is None:
            other_reflinks = self.get_links(rel=rel, for_entrypath=for_entrypath)
            timestamp = strftime("%Y%m%d%H%M%S", gmtime())
            filename = "%s.%s-%s-%d" % (
                base_entry.basename, rel, timestamp, len(other_reflinks))
        entry = self._create_file_entry(
            filename, content_or_file,
            hashes=hashes,
            ref_hash_spec=base_entry._hash_spec)
        if last_modified is not None:
            entry.last_modified = last_modified
        return self._add_link_to_file_entry(
            rel, entry, for_entrypath=for_entrypath)

    def remove_links(self, rel=None, basename=None, for_entrypath=None):
        linkdicts = self._get_inplace_linkdicts()
        del_links = self.get_links(rel=rel, basename=basename, for_entrypath=for_entrypath)
        was_deleted = []
        for link in del_links:
            link.entry.delete()
            linkdicts.remove(link.linkdict)
            was_deleted.append(link.relpath)
            threadlog.info("deleted %r link %s", link.rel, link.relpath)
        if linkdicts:
            for relpath in was_deleted:
                self.remove_links(for_entrypath=relpath)
        if was_deleted:
            self._mark_dirty()

    def get_links(
        self,
        rel: Rel | None = None,
        basename: str | None = None,
        entrypath: ELink | str | None = None,
        for_entrypath: ELink | str | None = None,
    ) -> list[ELink]:
        if isinstance(for_entrypath, ELink):
            for_entrypath = for_entrypath.relpath
        elif for_entrypath is not None:
            assert "#" not in for_entrypath

        def fil(link):
            return (
                (not rel or rel == link.rel)
                and (not basename or basename == link.basename)
                and (not entrypath or entrypath in (link.entrypath, link.relpath))
                and (not for_entrypath or for_entrypath == link.for_entrypath)
            )

        return list(filter(fil, [ELink(self.filestore, linkdict, self.project, self.version)
                           for linkdict in self.verdata.get("+elinks", [])]))

    def _create_file_entry(
        self,
        basename: str,
        content_or_file: ContentOrFile,
        *,
        hashes: Digests | None = None,
        ref_hash_spec: str | None = None,
    ) -> MutableFileEntry:
        entry = self.filestore.store(
            user=self.stage.username, index=self.stage.index,
            basename=basename,
            content_or_file=content_or_file,
            dir_hash_spec=ref_hash_spec,
            hashes=hashes)
        entry.project = self.project
        entry.version = self.version
        return entry

    def _mark_dirty(self) -> None:
        self.stage._set_versiondata(self.verdata)

    def _get_inplace_linkdicts(self):
        return self.verdata.setdefault("+elinks", [])

    def _add_link_to_file_entry(
        self,
        rel: Rel,
        file_entry: BaseFileEntry,
        for_entrypath: ELink | str | None = None,
    ) -> ELink:
        if isinstance(for_entrypath, ELink):
            for_entrypath = for_entrypath.relpath
        elif for_entrypath is not None:
            assert "#" not in for_entrypath
        new_linkdict = {
            "rel": str(rel),
            "entrypath": file_entry.relpath,
            "hash_spec": file_entry._hash_spec,
            "hashes": file_entry.hashes,
            "_log": [],
        }
        if for_entrypath:
            new_linkdict["for_entrypath"] = for_entrypath
        linkdicts = self._get_inplace_linkdicts()
        linkdicts.append(new_linkdict)
        threadlog.info("added %r link %s", rel, file_entry.relpath)
        self._mark_dirty()
        return ELink(self.filestore, new_linkdict, self.project, self.version)


class MutableLinkStore(LinkStore):
    def __init__(self, stage, project, version):
        super().__init__(stage, project, version)
        self.verdata = get_mutable_deepcopy(self.verdata)


@total_ordering
class SimplelinkMeta:
    """ helper class to provide information for items from get_simplelinks() """

    __slots__ = (
        "__basename",
        "__cmpval",
        "__ext",
        "__hash_spec",
        "__hashes",
        "__name",
        "__path",
        "__url",
        "__version",
        "core_metadata",
        "href",
        "key",
        "require_python",
        "yanked",
    )
    __cmpval: tuple | NotSet
    __hashes: Digests | NotSet

    def __init__(
        self,
        link_info: tuple[str, str, RequiresPython, Yanked],
        *,
        core_metadata: bool = False,
    ) -> None:
        self.__basename = notset
        self.__cmpval = notset
        self.__ext = notset
        self.__hash_spec = notset
        self.__hashes = notset
        self.__name = notset
        self.__path = notset
        self.__url = notset
        self.__version = notset
        self.core_metadata = False
        (self.key, self.href, self.require_python, self.yanked) = link_info
        if core_metadata and self.basename.endswith(".whl"):
            self.core_metadata = True

    def __hash__(self) -> int:
        return hash(
            (
                self.__basename,
                self.__cmpval,
                self.__ext,
                self.__hash_spec,
                self.__hashes,
                self.__name,
                self.__path,
                self.__url,
                self.__version,
                self.core_metadata,
                self.href,
                self.key,
                self.require_python,
                self.yanked,
            )
        )

    def __eq__(self, other: object) -> bool:
        if isinstance(other, type(self)):
            other = other.cmpval
        return self.cmpval == other

    def __lt__(self, other: Any) -> bool:
        if isinstance(other, type(self)):
            other = other.cmpval
        return self.cmpval < other

    def __getitem__(self, index):
        warnings.warn(
            "Item access for SimplelinkMeta is deprecated, "
            "use attributes instead.",
            DeprecationWarning,
            stacklevel=2)
        if index == 0:  # noqa: SIM116
            return self.key
        elif index == 1:
            return self.href
        elif index == 2:
            return self.require_python
        elif index == 3:
            return self.yanked
        raise IndexError(f"{self.__class__.__name__} index out of range")

    def __splitbasename(self) -> None:
        (self.__name, self.__version, self.__ext) = splitbasename(
            self.basename, checkarch=False)

    def __parse_url(self) -> None:
        url = URL(self.href)
        self.__basename = url.basename
        self.__hash_spec = url.hash_spec
        self.__hashes = Digests()
        if hash_type := url.hash_type:
            self.__hashes[hash_type] = url.hash_value
        self.__path = url.path

    @property
    def basename(self) -> str:
        if self.__basename is notset:
            self.__parse_url()
        if TYPE_CHECKING:
            assert isinstance(self.__basename, str)
        return self.__basename

    @property
    def hash_spec(self) -> str:
        if self.__hash_spec is notset:
            self.__parse_url()
        if TYPE_CHECKING:
            assert isinstance(self.__hash_spec, str)
        return self.__hash_spec

    @property
    def hashes(self) -> Digests:
        if self.__hashes is notset:
            self.__parse_url()
        if TYPE_CHECKING:
            assert isinstance(self.__hashes, Digests)
        return self.__hashes

    @property
    def path(self) -> str:
        if self.__path is notset:
            self.__parse_url()
        if TYPE_CHECKING:
            assert isinstance(self.__path, str)
        return self.__path

    @property
    def name(self) -> str:
        if self.__name is notset:
            self.__splitbasename()
        if TYPE_CHECKING:
            assert isinstance(self.__name, str)
        return self.__name

    @property
    def version(self) -> str:
        if self.__version is notset:
            self.__splitbasename()
        if TYPE_CHECKING:
            assert isinstance(self.__version, str)
        return self.__version

    @property
    def ext(self) -> str:
        if self.__ext is notset:
            self.__splitbasename()
        if TYPE_CHECKING:
            assert isinstance(self.__ext, str)
        return self.__ext

    @property
    def cmpval(self) -> tuple[Version, NormalizedName, str]:
        if self.__cmpval is notset:
            self.__cmpval = (
                parse_version(self.version),
                normalize_name(self.name),
                self.ext)
        if TYPE_CHECKING:
            assert isinstance(self.__cmpval, tuple)
            assert isinstance(self.__cmpval[0], Version)
            assert isinstance(self.__cmpval[1], NormalizedName)
            assert isinstance(self.__cmpval[2], str)
        return self.__cmpval

    def __repr__(self) -> str:
        clsname = f"{self.__class__.__module__}.{self.__class__.__name__}"
        return (
            f"<{clsname} "
            f"key={self.key!r} "
            f"href={self.href!r} "
            f"core_metadata={self.core_metadata!r} "
            f"require_python={self.require_python!r} "
            f"yanked={self.yanked!r}>"
        )


def make_key_and_href(entry):
    # entry is either an ELink or a filestore.FileEntry instance.
    # both provide a "relpath" attribute which points to a file entry.
    href = entry.relpath
    if entry._hash_spec:
        href += "#" + entry._hash_spec
    return entry.basename, href


def normalize_bases(model, bases):
    # check and normalize base indices
    messages = []
    newbases = []
    for base in bases:
        try:
            stage_base = model.getstage(base)
        except ValueError:
            messages.append(f"invalid base index spec: {base!r}")
        else:
            if stage_base is None:
                messages.append(f"base index {base!r} does not exist")
            else:
                newbases.append(stage_base.name)
    if messages:
        raise InvalidIndexconfig(messages)
    return tuple(newbases)


def add_keys(xom: XOM, keyfs: KeyFS) -> None:
    # users and index configuration
    keyfs.add_key("USER", "{user}/.config", dict)
    keyfs.add_key("USERLIST", ".config", set)

    # type mirror related data
    keyfs.add_key("PYPIFILE_NOMD5", "{user}/{index}/+e/{dirname}/{basename}", dict)
    keyfs.add_key("MIRRORNAMESINIT", "{user}/{index}/.mirrornameschange", int)

    # type "stage" related
    keyfs.add_key("PROJSIMPLELINKS", "{user}/{index}/{project}/.simple", dict)
    keyfs.add_key("PROJVERSIONS", "{user}/{index}/{project}/.versions", set)
    keyfs.add_key("PROJVERSION", "{user}/{index}/{project}/{version}/.config", dict)
    keyfs.add_key("PROJNAMES", "{user}/{index}/.projects", set)
    keyfs.add_key("STAGEFILE",
                  "{user}/{index}/+f/{hashdir_a}/{hashdir_b}/{filename}", dict)

    sub = EventSubscribers(xom)
    cast("PTypedKey", keyfs.PROJVERSION).on_key_change(sub.on_changed_version_config)
    cast("PTypedKey", keyfs.STAGEFILE).on_key_change(sub.on_changed_file_entry)
    cast("PTypedKey", keyfs.MIRRORNAMESINIT).on_key_change(sub.on_mirror_initialnames)
    cast("PTypedKey", keyfs.USER).on_key_change(sub.on_userchange)


class EventSubscribers:
    """ the 'on_' functions are called within in the notifier thread. """
    def __init__(self, xom):
        self.xom = xom

    def on_changed_version_config(self, ev):
        """ when version config is changed for a project in a stage"""
        params = ev.typedkey.params
        user = params["user"]
        index = params["index"]
        keyfs = self.xom.keyfs
        hook = self.xom.config.hook
        with keyfs.read_transaction(at_serial=ev.at_serial) as tx:
            # find out if metadata changed
            if ev.back_serial == -1:
                old = {}
            else:
                assert ev.back_serial < ev.at_serial
                try:
                    old = tx.get_value_at(ev.typedkey, ev.back_serial)
                except KeyError:
                    old = {}

            # XXX slightly flaky logic for detecting metadata changes
            metadata = ev.value
            source = metadata or old
            project, version = source["name"], source["version"]
            if metadata != old:
                stage = self.xom.model.getstage(user, index)
                hook.devpiserver_on_changed_versiondata(
                    stage=stage, project=project,
                    version=version, metadata=metadata)

    def on_changed_file_entry(self, ev):
        """ when a file entry is modified. """
        params = ev.typedkey.params
        user = params.get("user")
        index = params.get("index")
        keyfs = self.xom.keyfs
        with keyfs.read_transaction(at_serial=ev.at_serial):
            stage = self.xom.model.getstage(user, index)
            if stage is not None and stage.ixconfig["type"] == "mirror":
                return  # we don't trigger on file changes of pypi mirror
            entry = FileEntry(ev.typedkey, meta=ev.value)
            if not entry.project or not entry.version:
                # the entry was deleted
                self.xom.config.hook.devpiserver_on_remove_file(
                    stage=stage,
                    relpath=ev.typedkey.relpath
                )
                return
            name = entry.project
            assert name == normalize_name(name)
            linkstore = stage.get_linkstore_perstage(name, entry.version)
            links = linkstore.get_links(basename=entry.basename)
            if len(links) == 1:
                self.xom.config.hook.devpiserver_on_upload(
                    stage=stage, project=name,
                    version=entry.version,
                    link=links[0])

    def on_mirror_initialnames(self, ev):
        """ when projectnames are first loaded into a mirror. """
        params = ev.typedkey.params
        user = params.get("user")
        index = params.get("index")
        keyfs = self.xom.keyfs
        with keyfs.read_transaction(at_serial=ev.at_serial):
            stage = self.xom.model.getstage(user, index)
            if stage is not None and stage.ixconfig["type"] == "mirror":
                self.xom.config.hook.devpiserver_mirror_initialnames(
                    stage=stage,
                    projectnames=stage.list_projects_perstage()
                )

    def on_userchange(self, ev):
        """ when user data changes. """
        params = ev.typedkey.params
        username = params.get("user")
        keyfs = self.xom.keyfs
        with keyfs.read_transaction(at_serial=ev.at_serial) as tx:

            if ev.back_serial > -1:
                try:
                    old = tx.get_value_at(ev.typedkey, ev.back_serial)
                except KeyError:
                    # the user was previously deleted
                    old = {}
                old_indexes = set(old.get("indexes", {}))
            else:
                old_indexes = set()
            threadlog.debug("old indexes: %s", old_indexes)

            user = self.xom.model.get_user(username)
            if user is None:
                # deleted
                return
            userconfig = user.key.get()
            for name in userconfig.get("indexes", {}):
                if name not in old_indexes:
                    stage = user.getstage(name)
                    self.xom.config.hook.devpiserver_stage_created(stage=stage)
