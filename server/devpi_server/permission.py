from __future__ import annotations

from .compat import StrEnum


class Permission(StrEnum):
    DelEntry = "del_entry"
    DelProject = "del_project"
    DelVerdata = "del_verdata"
    IndexCreate = "index_create"
    IndexDelete = "index_delete"
    IndexModify = "index_modify"
    PkgRead = "pkg_read"
    PyPISubmit = "pypi_submit"
    ToxresultUpload = "toxresult_upload"
    Upload = "upload"
    UserCreate = "user_create"
    UserDelete = "user_delete"
    UserLogin = "user_login"
    UserModify = "user_modify"
    UserModifyPassword = "user_modify_password"
