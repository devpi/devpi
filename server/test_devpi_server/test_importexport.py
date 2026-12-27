from contextlib import contextmanager
from devpi_common.archive import Archive
from devpi_common.archive import zip_dict
from devpi_common.metadata import Version
from devpi_common.types import VersionStr
from devpi_common.types import parse_hash_spec
from devpi_common.url import URL
from devpi_server.config import hookimpl
from devpi_server.filestore import get_hashes
from devpi_server.filestore import make_splitdir
from devpi_server.filestore import relpath_prefix
from devpi_server.importexport import Exporter
from devpi_server.importexport import IndexTree
from devpi_server.importexport import do_export
from devpi_server.importexport import do_import
from devpi_server.main import Fatal
from devpi_server.normalized import normalize_name
from io import BytesIO
import devpi_server
import importlib.resources
import json
import os
import pytest
import re
import shutil
import sys


def make_export(tmpdir, terminalwriter, xom):
    xom.config.init_nodeinfo()
    return do_export(tmpdir, terminalwriter, xom)


pytestmark = [pytest.mark.notransaction]


def test_has_users_or_stages(xom):
    from devpi_server.importexport import has_users_or_stages
    with xom.keyfs.write_transaction():
        assert not has_users_or_stages(xom)
        user = xom.model.create_user("user", "password", email="some@email.com")
        assert has_users_or_stages(xom)
        stage = xom.model.getstage("user", "dev")
        assert stage is None
        user.create_stage("dev", bases=(), type="stage", volatile=False)
        assert has_users_or_stages(xom)
        stage = xom.model.getstage("user/dev")
        stage.delete()
        user.delete()
        assert not has_users_or_stages(xom)
        stage = xom.model.getstage("root", "pypi")
        stage.delete()
        assert not has_users_or_stages(xom)
        (root,) = xom.model.get_userlist()
        root.delete()
        assert not has_users_or_stages(xom)
        assert xom.model.get_userlist() == []


def test_not_exists(tmpdir, terminalwriter, xom):
    p = tmpdir.join("hello")
    with pytest.raises(Fatal):
        do_import(p, terminalwriter, xom)


def test_import_wrong_dumpversion(tmpdir, terminalwriter, xom):
    tmpdir.join("dataindex.json").write('{"dumpversion": "0"}')
    with pytest.raises(Fatal):
        do_import(tmpdir, terminalwriter, xom)


def test_empty_export(tmpdir, terminalwriter, xom):
    xom.config.init_nodeinfo()
    ret = make_export(tmpdir, terminalwriter, xom)
    assert not ret
    data = json.loads(tmpdir.join("dataindex.json").read())
    assert data["dumpversion"] == Exporter.DUMPVERSION
    assert data["pythonversion"] == list(sys.version_info)
    assert data["devpi_server"] == devpi_server.__version__
    with pytest.raises(Fatal):
        make_export(tmpdir, terminalwriter, xom)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("devpi-export", "new or empty destination for data from --serverdir."),
        ("devpi-import", "source of the data to import into --serverdir."),
    ],
)
def test_import_export_help(command, expected, capsys):
    from devpi_server.importexport import export
    from devpi_server.importexport import import_

    main = export if command == "devpi-export" else import_
    with pytest.raises(SystemExit) as excinfo:
        main(argv=[command, "--help"])
    assert excinfo.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert f"directory {expected}" in help_text
    assert f"{expected} [None]" not in help_text


def test_export_empty_serverdir(tmpdir, capfd, monkeypatch, storage_args):
    from devpi_server.importexport import export
    empty = tmpdir.join("empty").ensure(dir=True)
    export_dir = tmpdir.join("export")
    monkeypatch.setattr("devpi_server.main.configure_logging", lambda a: None)
    ret = export(argv=[
        "devpi-export",
        "--serverdir", str(empty),
        *storage_args(empty),
        export_dir.strpath])
    out, err = capfd.readouterr()
    assert empty.listdir() == []
    assert ret == 1
    assert out == ''
    assert ("The path '%s' contains no devpi-server data" % empty) in err


def test_export_import(tmpdir, capfd, monkeypatch, sorted_serverdir, storage_args):
    from devpi_server.importexport import export
    from devpi_server.importexport import import_
    from devpi_server.init import init
    monkeypatch.setattr("devpi_server.main.configure_logging", lambda a: None)
    clean = tmpdir.join("clean").ensure(dir=True)
    ret = init(argv=[
        "devpi-init",
        "--serverdir", str(clean),
        *storage_args(clean)])
    assert ret == 0
    export_dir = tmpdir.join("export")
    ret = export(argv=[
        "devpi-export",
        "--serverdir", str(clean),
        *storage_args(clean),
        export_dir.strpath])
    assert ret == 0
    import_dir = tmpdir.join("import")
    ret = import_(argv=[
        "devpi-import",
        "--serverdir", str(import_dir),
        *storage_args(import_dir),
        "--no-events",
        export_dir.strpath])
    assert ret == 0
    out, err = capfd.readouterr()
    assert sorted_serverdir(clean) == sorted_serverdir(import_dir)
    assert 'import_all: importing finished' in out
    assert err == ''


def test_export_import_no_root_pypi(
    tmpdir, capfd, monkeypatch, sorted_serverdir, storage_args
):
    from devpi_server.importexport import export
    from devpi_server.importexport import import_
    from devpi_server.init import init
    monkeypatch.setattr("devpi_server.main.configure_logging", lambda a: None)
    clean = tmpdir.join("clean").ensure(dir=True)
    ret = init(argv=[
        "devpi-init",
        "--serverdir", str(clean),
        *storage_args(clean),
        "--no-root-pypi"])
    assert ret == 0
    export_dir = tmpdir.join("export")
    ret = export(argv=[
        "devpi-server",
        "--serverdir", str(clean),
        *storage_args(clean),
        export_dir.strpath])
    assert ret == 0
    # first we test regular import
    import1_dir = tmpdir.join("import1")
    ret = import_(
        argv=[
            "devpi-import",
            "--serverdir",
            str(import1_dir),
            *storage_args(import1_dir),
            "--no-events",
            export_dir.strpath,
        ]
    )
    assert ret == 0
    out, err = capfd.readouterr()
    assert sorted_serverdir(clean) == sorted_serverdir(import1_dir)
    assert 'import_all: importing finished' in out
    assert err == ''
    # now we add --no-root-pypi
    import2_dir = tmpdir.join("import2")
    ret = import_(
        argv=[
            "devpi-import",
            "--serverdir",
            str(import2_dir),
            *storage_args(import2_dir),
            "--no-events",
            "--no-root-pypi",
            export_dir.strpath,
        ]
    )
    assert ret == 0
    out, err = capfd.readouterr()
    assert sorted_serverdir(clean) == sorted_serverdir(import2_dir)
    assert 'import_all: importing finished' in out
    assert err == ''


def test_import_on_existing_server_data(tmpdir, terminalwriter, xom):
    with xom.keyfs.write_transaction():
        xom.model.create_user("someuser", password="qwe")
    assert not make_export(tmpdir, terminalwriter, xom)
    with pytest.raises(Fatal):
        do_import(tmpdir, terminalwriter, xom)


class TestIndexTree:
    def test_basic(self):
        tree = IndexTree()
        tree.add("name1", ["name2"])
        tree.add("name2", ["name3"])
        tree.add("name3", None)
        assert list(tree.iternames()) == ["name3", "name2", "name1"]

    def test_multi_inheritance(self):
        tree = IndexTree()
        tree.add("name1", ["name2", "name3"])
        tree.add("name2", ["name4"])
        tree.add("name3", [])
        tree.add("name4", [])
        names = list(tree.iternames())
        assert len(names) == 4
        assert names.index("name1") > names.index("name2")
        assert names.index("name2") > names.index("name4")
        assert names.index("name1") == 3


class TestImportExport:
    @pytest.fixture
    def makeimpexp(self, makemapp, gen_path, storage_args):
        class ImpExp:
            def __init__(self, options=()):
                from devpi_server.main import set_state_version
                self.exportdir = gen_path()
                self.mapp1 = makemapp()
                set_state_version(self.mapp1.xom.config)
                self.options = options

            def copy_testdata(self, name):
                files = importlib.resources.files("test_devpi_server")
                with importlib.resources.as_file(
                    files / "importexportdata" / name
                ) as path:
                    shutil.copytree(path, self.exportdir, dirs_exist_ok=True)

            def export(self):
                from devpi_server.importexport import export
                argv = [
                    "devpi-export",
                    "--serverdir", str(self.mapp1.xom.config.server_path),
                    *storage_args(self.mapp1.xom.config.server_path),
                    *self.options,
                    self.exportdir]
                assert export(argv=argv) == 0

            def import_testdata(self, name, options=()):
                from devpi_server.importexport import import_

                files = importlib.resources.files("test_devpi_server")
                with importlib.resources.as_file(files / "importexportdata") as path:
                    serverdir = gen_path()
                    argv = [
                        "devpi-import",
                        "--no-events",
                        "--serverdir", serverdir,
                        *storage_args(serverdir),
                        *options,
                        path / name]
                    assert import_(argv=argv) == 0
                return makemapp(options=["--serverdir", serverdir])

            def new_import(self, options=(), plugin=None):
                from devpi_server.config import get_pluginmanager
                from devpi_server.importexport import import_
                serverdir = gen_path()
                argv = [
                    "devpi-import",
                    "--no-events",
                    "--serverdir", serverdir,
                    *storage_args(serverdir),
                    *options,
                    self.exportdir]
                pm = get_pluginmanager()
                if plugin is not None:
                    pm.register(plugin)
                assert import_(pluginmanager=pm, argv=argv) == 0
                mapp2 = makemapp(options=["--serverdir", serverdir])
                if plugin is not None:
                    mapp2.xom.config.pluginmanager.register(plugin)
                return mapp2

            @contextmanager
            def update_dataindex_json(self):
                path = self.exportdir.joinpath("dataindex.json")
                if path.exists():
                    with path.open() as f:
                        data = json.load(f)
                else:
                    data = {}
                yield data
                with path.open("w") as f:
                    json.dump(data, f)

        return ImpExp

    @pytest.fixture
    def impexp(self, makeimpexp):
        return makeimpexp()

    def test_md5_checksum_mismatch(self, impexp, terminalwriter, xom):
        mapp1 = impexp.mapp1
        api1 = mapp1.create_and_use()
        content = b'content1'
        hashes = get_hashes(content)
        mapp1.upload_file_pypi("hello-1.0.tar.gz", content, "hello", "1.0")
        impexp.export()
        with impexp.update_dataindex_json() as data:
            (filedata,) = data["indexes"][api1.stagename]["files"]
            assert (
                filedata["entrymapping"].pop("hash_spec") == hashes.get_default_spec()
            )
            filedata["entrymapping"].pop("hashes")
            filedata["entrymapping"]["md5"] = "foo"
        with pytest.raises(
            Fatal,
            match=re.escape(
                "hello-1.0.tar.gz: md5 mismatch, got 7e55db001d319a94b0b713529a756623, expected foo"
            ),
        ):
            do_import(impexp.exportdir, terminalwriter, xom)

    def test_created_and_modified_old_data(self, impexp, mock, monkeypatch):
        from time import strftime
        import datetime
        gmtime_mock = mock.Mock()
        monkeypatch.setattr("devpi_server.model.gmtime", gmtime_mock)
        import_time = datetime.datetime(2021, 2, 22, 10, 51, 51).timetuple()
        gmtime_mock.return_value = import_time
        mapp = impexp.import_testdata('nocreatedmodified')
        users = mapp.getuserlist()
        # the import time is used for root
        assert users["root"]["created"] == strftime("%Y-%m-%dT%H:%M:%SZ", import_time)
        assert "modified" not in users["root"]
        # the epoch is used for users
        assert users["user1"]["created"] == "1970-01-01T00:00:00Z"
        assert "modified" not in users["user1"]

    def test_created_and_modified_existing_data(self, impexp):
        mapp = impexp.import_testdata('createdmodified')
        users = mapp.getuserlist()
        # the time from the import data is used
        assert users["root"]["created"] == "2020-01-01T11:11:00Z"
        assert users["root"]["modified"] == "2020-01-02T12:12:00Z"

    def test_created_and_modified_roundtrip(self, impexp):
        mapp1 = impexp.mapp1
        mapp1.create_and_use()
        first_user = mapp1.api.user
        mapp1.modify_user(first_user, email='foo@example.com')
        mapp1.create_and_use()
        second_user = mapp1.api.user
        users1 = mapp1.getuserlist()
        impexp.export()
        mapp2 = impexp.new_import()
        users2 = mapp2.getuserlist()
        assert users1["root"]["created"] == users2["root"]["created"]
        assert "modified" not in users1["root"]
        assert "modified" not in users2["root"]
        assert users1[first_user]["created"] == users2[first_user]["created"]
        assert users1[first_user]["modified"] == users2[first_user]["modified"]
        assert users1[second_user]["created"] == users2[second_user]["created"]
        assert "modified" not in users1[second_user]
        assert "modified" not in users2[second_user]

    def test_importing_multiple_indexes_with_releases(self, impexp):
        mapp1 = impexp.mapp1
        api1 = mapp1.create_and_use()
        content1 = b'content1'
        mapp1.upload_file_pypi("hello-1.0.tar.gz", content1, "hello", "1.0")
        hash_spec1 = get_hashes(content1).get_default_spec()
        hashdir1 = "/".join(make_splitdir(hash_spec1))
        path, = mapp1.get_release_paths("hello")
        path = path.strip("/")
        stagename2 = api1.user + "/" + "dev6"
        api2 = mapp1.create_index(stagename2)
        content2 = b'content2'
        mapp1.upload_file_pypi("pkg1-1.0.tar.gz", content2, "pkg1", "1.0")
        hash_spec2 = get_hashes(content2).get_default_spec()
        hashdir2 = "/".join(make_splitdir(hash_spec2))
        impexp.export()
        mapp2 = impexp.new_import()
        mapp2.use(api1.stagename)
        assert mapp2.get_release_paths('hello') == [
            f'/user1/dev/+f/{hashdir1}/hello-1.0.tar.gz']
        mapp2.use(api2.stagename)
        assert mapp2.get_release_paths('pkg1') == [
            f'/user1/dev6/+f/{hashdir2}/pkg1-1.0.tar.gz']

    def test_uuid(self, impexp):
        nodeinfo1 = impexp.mapp1.xom.config.nodeinfo
        impexp.export()
        nodeinfo2 = impexp.new_import().xom.config.nodeinfo
        assert nodeinfo1["uuid"] != nodeinfo2["uuid"]

    def test_two_indexes_inheriting(self, impexp):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        stagename2 = api.user + "/" + "dev6"
        mapp1.create_index(stagename2, indexconfig=dict(bases=api.stagename))
        impexp.export()
        mapp2 = impexp.new_import()
        assert api.user in mapp2.getuserlist()
        indexlist = mapp2.getindexlist(api.user)
        assert stagename2 in indexlist
        assert indexlist[stagename2]["bases"] == [api.stagename]

    def test_indexes_custom_data(self, impexp):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        mapp1.set_custom_data(42)
        impexp.export()
        mapp2 = impexp.new_import()
        assert api.user in mapp2.getuserlist()
        indexlist = mapp2.getindexlist(api.user)
        assert indexlist[api.stagename]["custom_data"] == 42

    def test_indexes_mirror_whitelist(self, impexp):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        mapp1.set_mirror_whitelist("*")
        impexp.export()
        mapp2 = impexp.new_import()
        assert api.user in mapp2.getuserlist()
        indexlist = mapp2.getindexlist(api.user)
        assert indexlist[api.stagename]["mirror_whitelist"] == ["*"]

    def test_indexes_mirror_whitelist_project(self, impexp):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        mapp1.upload_file_pypi("hello-1.0.tar.gz", b"content1", "hello", "1.0")
        mapp1.set_mirror_whitelist("hello")
        impexp.export()
        mapp2 = impexp.new_import()
        assert api.user in mapp2.getuserlist()
        indexlist = mapp2.getindexlist(api.user)
        assert indexlist[api.stagename]["mirror_whitelist"] == ["hello"]

    def test_indexes_pypi_whitelist(self, impexp):
        mapp1 = impexp.mapp1
        api1 = mapp1.create_and_use()
        api2 = mapp1.create_and_use()
        impexp.export()
        with impexp.update_dataindex_json() as data:
            for k in list(data["indexes"][api1.stagename]["indexconfig"]):
                if k.startswith("mirror_"):
                    data["indexes"][api1.stagename]["indexconfig"].pop(k)
            data["indexes"][api1.stagename]["indexconfig"]["pypi_whitelist"] = []
            for k in list(data["indexes"][api2.stagename]["indexconfig"]):
                if k.startswith("mirror_"):
                    data["indexes"][api2.stagename]["indexconfig"].pop(k)
            data["indexes"][api2.stagename]["indexconfig"]["pypi_whitelist"] = ["*"]
        mapp2 = impexp.new_import()
        assert api1.user in mapp2.getuserlist()
        indexlist1 = mapp2.getindexlist(api1.user)
        assert indexlist1[api1.stagename]["mirror_whitelist"] == []
        assert api2.user in mapp2.getuserlist()
        indexlist2 = mapp2.getindexlist(api2.user)
        assert indexlist2[api2.stagename]["mirror_whitelist"] == ["*"]

    @pytest.mark.parametrize('acltype', ('upload', 'toxresult_upload'))
    def test_indexes_acl(self, impexp, acltype):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        mapp1.set_acl(['user1'], acltype=acltype)
        impexp.export()
        mapp2 = impexp.new_import()
        assert api.user in mapp2.getuserlist()
        indexlist = mapp2.getindexlist(api.user)
        assert indexlist[api.stagename]["acl_" + acltype] == ['user1']

    def test_acl_toxresults_upload_default(self, impexp):
        mapp = impexp.import_testdata('toxresult_upload_default')
        with mapp.xom.keyfs.read_transaction():
            stage = mapp.xom.model.getstage('root/dev')
            assert stage.ixconfig['acl_toxresult_upload'] == [u':ANONYMOUS:']

    def test_bases_cycle(self, impexp):
        mapp = impexp.import_testdata('basescycle')
        with mapp.xom.keyfs.read_transaction():
            stage = mapp.xom.model.getstage('root/dev')
            assert stage.ixconfig['bases'] == ('root/dev',)

    def test_deleted_base(self, impexp):
        mapp = impexp.import_testdata('deletedbase')
        with mapp.xom.keyfs.read_transaction():
            assert mapp.xom.model.getstage('root/removed') is None
            stage = mapp.xom.model.getstage('root/dev1')
            assert stage.ixconfig['bases'] == ('root/removed',)
            stage = mapp.xom.model.getstage('root/dev2')
            assert stage.ixconfig['bases'] == ('root/removed',)
            stage = mapp.xom.model.getstage('root/dev3')
            assert stage.ixconfig['bases'] == ('root/dev2',)
            stage = mapp.xom.model.getstage('root/dev4')
            assert stage.ixconfig['bases'] == ('root/removed', 'root/pypi')
            stage = mapp.xom.model.getstage('root/dev5')
            assert stage.ixconfig['bases'] == ('root/removed', 'root/dev2')

    def test_bad_username(self, caplog, impexp):
        with pytest.raises(SystemExit):
            impexp.import_testdata('badusername')
        (record,) = caplog.getrecords('contains characters')
        assert 'root~foo.com' in record.message
        (record,) = caplog.getrecords('You could also try to edit')
        assert 'dataindex.json' in record.message

    def test_bad_indexname(self, caplog, impexp):
        with pytest.raises(SystemExit):
            impexp.import_testdata('badindexname')
        (record,) = caplog.getrecords('contains characters')
        assert 'root/pypi!Jo' in record.message
        (record,) = caplog.getrecords('You could also try to edit')
        assert 'dataindex.json' in record.message

    @pytest.mark.parametrize("norootpypi", [False, True])
    def test_import_no_user(self, impexp, norootpypi):
        from devpi_server.main import _pypi_ixconfig_default

        options = ("--no-root-pypi",) if norootpypi else ()
        mapp = impexp.import_testdata('nouser', options=options)
        with mapp.xom.keyfs.read_transaction():
            user = mapp.xom.model.get_user("root")
            assert user is not None
            stage = mapp.xom.model.getstage("root/pypi")
            if norootpypi:
                assert stage is None
            else:
                assert stage.ixconfig == _pypi_ixconfig_default

    def test_import_user_with_extra_data(self, impexp):
        mapp1 = impexp.mapp1
        api1 = mapp1.create_and_use()
        impexp.export()
        with impexp.update_dataindex_json() as data:
            data["users"][api1.user]["gobbledygook"] = "foo"
        mapp2 = impexp.new_import()
        with mapp2.xom.keyfs.read_transaction():
            user = mapp2.xom.model.get_user(api1.user)
            # unknown keys are not shown by default
            assert "gobbledygook" not in user.get()
            assert user.get(credentials=True)["gobbledygook"] == "foo"

    @pytest.mark.parametrize("norootpypi", [False, True])
    def test_import_no_root_pypi(self, impexp, norootpypi):
        from devpi_server.main import _pypi_ixconfig_default

        options = ("--no-root-pypi",) if norootpypi else ()
        mapp = impexp.import_testdata('nouser', options=options)
        with mapp.xom.keyfs.read_transaction():
            user = mapp.xom.model.get_user("root")
            assert user is not None
            stage = mapp.xom.model.getstage("root/pypi")
            if norootpypi:
                assert stage is None
            else:
                assert stage.ixconfig == _pypi_ixconfig_default

    def test_include_mirrordata(self, makeimpexp, maketestapp, pypistage):
        impexp = makeimpexp(options=('--include-mirrored-files',))
        mapp1 = impexp.mapp1
        testapp = maketestapp(mapp1.xom)
        api = mapp1.use('root/pypi')
        pypistage.mock_simple(
            "pack-age",
            '<a href="/pack.age-0.9.tar.gz" />\n'
            '<a href="/pack.age-0.9-1.tar.gz" />\n'
            '<a href="/pack.age-1.0.zip" />\n'
            '<a href="/pack.age-1.1.zip#sha256=a665a45920422f9d417e4867efdc4fb8a04a1f3fff1fa07e998e86f7f7a27ae3" />\n'
            '<a href="/pack.age-1.2.zip#sha256=b3a8e0e1f9ab1bfe3a36f231f676f78bb30a519d2b21e6c530c0eee8ebb4a5d0" data-yanked="" />\n'
            '<a href="/pack.age-2.0.zip#sha256=35a9e381b1a27567549b5f8a6f783c167ebf809f1c4d6a9e367240484d8ce281" data-requires-python="&gt;=3.5" />',
        )
        content1 = b"abc"
        hashdir1 = relpath_prefix(content1)
        pypistage.mock_extfile("/pack.age-0.9-1.tar.gz", content1)
        content2 = b"123"
        hashdir2 = relpath_prefix(content2)
        pypistage.mock_extfile("/pack.age-1.1.zip", content2)
        content3 = b"456"
        hashdir3 = relpath_prefix(content3)
        pypistage.mock_extfile("/pack.age-1.2.zip", content3)
        content4 = b"789"
        hashdir4 = relpath_prefix(content4)
        pypistage.mock_extfile("/pack.age-2.0.zip", content4)
        r = testapp.get(api.index + "/+simple/pack-age/")
        assert r.status_code == 200
        # fetch some files, so they are included in the dump
        (link1, _, _, link2, link3, link4) = sorted(
            (x.attrs["href"] for x in r.html.select("a")),
            key=lambda x: x.split("/")[-1],
        )
        baseurl = URL(r.request.url)
        r = testapp.get(baseurl.joinpath(link1).url)
        assert r.body == b"abc"
        r = testapp.get(baseurl.joinpath(link2).url)
        assert r.body == b"123"
        r = testapp.get(baseurl.joinpath(link3).url)
        assert r.body == b"456"
        r = testapp.get(baseurl.joinpath(link4).url)
        assert r.body == b"789"
        impexp.export()
        mapp2 = impexp.new_import()
        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            stage.offline = True
            projects = stage.list_projects_perstage()
            assert projects == {normalize_name("pack.age"): "pack-age"}
            links = sorted(
                (x.key, x.path, x.require_python, x.yanked)
                for x in stage.get_simplelinks_perstage("pack.age")
            )
            assert links == [
                (
                    "pack.age-0.9-1.tar.gz",
                    f"root/pypi/+f/{hashdir1}/pack.age-0.9-1.tar.gz",
                    None,
                    None,
                ),
                (
                    "pack.age-1.1.zip",
                    f"root/pypi/+f/{hashdir2}/pack.age-1.1.zip",
                    None,
                    None,
                ),
                (
                    "pack.age-1.2.zip",
                    f"root/pypi/+f/{hashdir3}/pack.age-1.2.zip",
                    None,
                    "",
                ),
                (
                    "pack.age-2.0.zip",
                    f"root/pypi/+f/{hashdir4}/pack.age-2.0.zip",
                    ">=3.5",
                    None,
                ),
            ]

    def test_mirrordata(self, impexp):
        hashes = get_hashes(b"content", additional_hash_types=("sha256",))
        hashdir = "/".join(make_splitdir(hashes.get_default_spec()))
        mapp = impexp.import_testdata('mirrordata')
        with mapp.xom.keyfs.read_transaction():
            stage = mapp.xom.model.getstage('root/pypi')
            stage.offline = True
            (link,) = stage.get_simplelinks_perstage("dddttt")
            link = stage.get_link_from_entrypath(link.href)
            assert link.project == "dddttt"
            assert link.version == "0.1.dev1"
            assert link.relpath == f'root/pypi/+f/{hashdir}/dddttt-0.1.dev1.tar.gz'
            assert (
                link.entrypath
                == f"root/pypi/+f/{hashdir}/dddttt-0.1.dev1.tar.gz#{hashes.best_available_spec}"
            )
            assert link.entry.hashes == hashes

    def test_modifiedpypi(self, impexp):
        mapp = impexp.import_testdata('modifiedpypi')
        with mapp.xom.keyfs.read_transaction():
            stage = mapp.xom.model.getstage('root/pypi')
            # test that we actually get the config from the import and not
            # the default PyPI settings
            assert stage.ixconfig['title'] == 'Modified PyPI'
            assert stage.ixconfig['mirror_url'] == 'https://example.com/simple/'
            assert stage.ixconfig['mirror_web_url_fmt'] == 'https://example.com/project/{name}/'

    def test_normalization(self, impexp):
        mapp = impexp.import_testdata('normalization')
        with mapp.xom.keyfs.read_transaction():
            stage = mapp.xom.model.getstage('root/dev')
            (link,) = stage.get_releaselinks("hello.pkg")
            assert link.project == "hello-pkg"
            link = stage.get_link_from_entrypath(link.entrypath)
            assert link.entry.file_get_content() == b"content"

    def test_normalization_merge(self, impexp):
        mapp = impexp.import_testdata('normalization_merge')
        with mapp.xom.keyfs.read_transaction():
            stage = mapp.xom.model.getstage('root/dev')
            links = sorted(
                stage.get_releaselinks("hello.pkg"),
                key=lambda x: Version(x.version))
            assert len(links) == 2
            assert links[0].project == "hello-pkg"
            assert links[1].project == "hello-pkg"
            assert links[0].version == "1.0"
            assert links[1].version == "1.1"
            link = stage.get_link_from_entrypath(links[0].entrypath)
            assert link.entry.file_get_content() == b"content1"
            link = stage.get_link_from_entrypath(links[1].entrypath)
            assert link.entry.file_get_content() == b"content2"

    def test_removed_index_plugin(self, caplog, impexp):
        # when a plugin for an index type is removed, the name is unknown
        # here we test that this throws an error
        with pytest.raises(SystemExit) as e:
            impexp.import_testdata('removedindexplugin')
        assert e.value.args == (1,)
        (record,) = [
            x for x in caplog.get_records("call")
            if 'Unknown index type' in x.message]
        assert "--skip-import-type custom" in record.message
        # now we test that we can skip the import
        mapp = impexp.import_testdata(
            'removedindexplugin', options=('--skip-import-type', 'custom'))
        with mapp.xom.keyfs.read_transaction():
            stage = mapp.xom.model.getstage('user/dev')
            assert stage is None
            userconfig = mapp.xom.model.get_user('user').get()
            assert userconfig['indexes'] == {}

    @pytest.mark.slow
    def test_upload_releasefile_with_toxresult(self, impexp, tox_result_data):
        from time import sleep
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        content = b'content'
        mapp1.upload_file_pypi("hello-1.0.tar.gz", content, "hello", "1.0")
        path, = mapp1.get_release_paths("hello")
        path = path.strip("/")
        toxresult_dump = json.dumps(tox_result_data)
        toxresult_hashes = get_hashes(toxresult_dump.encode())
        toxresult_hash = toxresult_hashes.get_default_value()
        r = mapp1.upload_toxresult("/%s" % path, toxresult_dump)
        toxresult_link = mapp1.getjson(f'/{r.json["result"]}')["result"]
        last_modified = toxresult_link["last_modified"]
        (hash_algo, hash_value) = parse_hash_spec(toxresult_link["hash_spec"])
        assert toxresult_link["hashes"] == toxresult_hashes
        assert hash_value == toxresult_hash
        sleep(1.5)
        impexp.export()
        mapp2 = impexp.new_import()
        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            (link,) = stage.get_releaselinks("hello")
            assert link.entry.file_get_content() == b"content"
            link = stage.get_link_from_entrypath(link.entrypath)
            (history_log,) = link.get_logs()
            assert history_log['what'] == 'upload'
            assert history_log['who'] == 'user1'
            assert history_log['dst'] == 'user1/dev'
            (result,) = stage.get_toxresults(link)
            assert result == tox_result_data
            linkstore = stage.get_linkstore_perstage(
                link.project, link.version)
            (tox_link,) = linkstore.get_links(rel="toxresult", for_entrypath=link)
            assert "\\" not in tox_link.entrypath, tox_link
            assert tox_link.best_available_hash_value == toxresult_hash
            assert tox_link.hashes == toxresult_hashes
            assert tox_link.entry.last_modified == last_modified
            (history_log,) = tox_link.get_logs()
            assert history_log['what'] == 'upload'
            assert history_log['who'] == 'user1'
            assert history_log['dst'] == 'user1/dev'

    def test_import_with_old_toxresult_naming_scheme(self, impexp):
        mapp = impexp.import_testdata('toxresult_naming_scheme')
        with mapp.xom.keyfs.read_transaction():
            stage = mapp.xom.model.getstage("root/dev")
            ls = stage.get_linkstore_perstage("hello", "0.9")
            (release,) = ls.get_links(rel="releasefile")
            (toxresult,) = ls.get_links(rel="toxresult")
            assert toxresult.for_entrypath == release.relpath
            # we expect the name from the imported data
            assert toxresult.basename == "hello-0.9.tar.gz.toxresult0"

    def test_import_with_wrong_toxresult_hash(self, impexp, tox_result_data):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        content = b"content"
        mapp1.upload_file_pypi("hello-1.0.tar.gz", content, "hello", "1.0")
        (path,) = mapp1.get_release_paths("hello")
        path = path.strip("/")
        toxresult_dump = json.dumps(tox_result_data)
        toxresult_hashes = get_hashes(toxresult_dump.encode())
        toxresult_hash = toxresult_hashes.get_default_value()
        r = mapp1.upload_toxresult(f"/{path}", toxresult_dump)
        toxresult_path = f"/{r.json['result']}"
        impexp.export()
        with impexp.update_dataindex_json() as data:
            files = data["indexes"][api.stagename]["files"]
            (releasefile,) = (x for x in files if x["type"] == "releasefile")
            (toxresult,) = (x for x in files if x["type"] == "toxresult")
            toxresult["entrymapping"]["hash_spec"] = releasefile["entrymapping"][
                "hash_spec"
            ]
            toxresult["entrymapping"]["hashes"] = releasefile["entrymapping"]["hashes"]
        mapp2 = impexp.new_import()
        toxresult_link = mapp2.getjson(toxresult_path)["result"]
        (_hash_algo, hash_value) = parse_hash_spec(toxresult_link["hash_spec"])
        assert toxresult_link["hashes"] == toxresult_hashes
        assert hash_value == toxresult_hash

    def test_import_without_history_log(self, impexp, tox_result_data):
        impexp.copy_testdata("no_history_log")
        filedir = (
            impexp.exportdir
            / "user1"
            / "dev"
            / "hello"
            / "9a0364b9e99bb480dd25e1f0284c8555"
        )
        filedir.mkdir()
        filedir.joinpath('hello-1.0.tar.gz.toxresult0').write_text(json.dumps(tox_result_data))

        mapp2 = impexp.new_import()
        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage('user1/dev')
            (link,) = stage.get_releaselinks("hello")
            assert link.entry.file_get_content() == b"content"
            link = stage.get_link_from_entrypath(link.entrypath)
            (history_log,) = link.get_logs()
            assert history_log['what'] == 'upload'
            assert history_log['who'] == '<import>'
            assert history_log['dst'] == 'user1/dev'
            (result,) = stage.get_toxresults(link)
            assert result == tox_result_data
            linkstore = stage.get_linkstore_perstage(
                link.project, link.version)
            tox_link, = linkstore.get_links(rel="toxresult", for_entrypath=link)
            (history_log,) = tox_link.get_logs()
            assert history_log['what'] == 'upload'
            assert history_log['who'] == '<import>'
            assert history_log['dst'] == 'user1/dev'

    def test_version_not_set_in_imported_versiondata(self, impexp):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        content = b'content'
        mapp1.upload_file_pypi("hello-1.0.tar.gz", content, "hello", "1.0")

        # simulate a data structure where "version" is missing
        with mapp1.xom.keyfs.write_transaction():
            stage = mapp1.xom.model.getstage(api.stagename)
            key_projversion = stage.key_projversion("hello", VersionStr("1.0"))
            with key_projversion.update() as verdata:
                del verdata["version"]
        impexp.export()

        # and check that it was derived while importing
        mapp2 = impexp.new_import()

        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            verdata = stage.get_versiondata_perstage("hello", "1.0")
            assert verdata["version"] == "1.0"
            (link,) = stage.get_releaselinks("hello")
            assert link.entry.file_get_content() == b"content"

    def test_same_filename_in_different_versions(self, impexp):
        # for some unknown reason, the same filename can be uploaded in two
        # different versions. Seems to be related to PEP440
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        content1 = b'content1'
        content2 = b'content2'
        mapp1.upload_file_pypi("hello-1.0.foo.tar.gz", content1, "hello", "1.0")
        mapp1.upload_file_pypi("hello-1.0.foo.tar.gz", content2, "hello", "1.0.foo")

        impexp.export()
        mapp2 = impexp.new_import()

        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            # first
            verdata = stage.get_versiondata_perstage("hello", "1.0")
            assert verdata["version"] == "1.0"
            (link,) = stage.get_linkstore_perstage("hello", "1.0").get_links()
            assert link.entry.file_get_content() == b"content1"
            # second
            verdata = stage.get_versiondata_perstage("hello", "1.0.foo")
            assert verdata["version"] == "1.0.foo"
            (link,) = stage.get_linkstore_perstage("hello", "1.0.foo").get_links()
            assert link.entry.file_get_content() == b"content2"

    def test_dashes_in_name_issue199(self, impexp):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        content = b'content'
        name = "plugin-ddpenc-3-5-1-rel"
        mapp1.upload_file_pypi(name + "-1.0.tar.gz", content, name, "1.0")
        with mapp1.xom.keyfs.write_transaction():
            stage = mapp1.xom.model.getstage(api.stagename)
            doccontent = zip_dict({"index.html": "<html><body>Hello"})
            link1 = stage.store_doczip(
                name, "1.0", doccontent, hashes=get_hashes(doccontent)
            )

        impexp.export()

        mapp2 = impexp.new_import()

        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            content = stage.get_doczip(name, "1.0")
            assert content == doccontent
            linkstore = stage.get_linkstore_perstage(name, "1.0")
            link2, = linkstore.get_links(rel="doczip")
            assert link2.basename == link1.basename

    def test_dashes_to_undescores_when_imported_from_v1(self, impexp):
        """ Much like the above case, but exported from a version 1.2 server,
            and the the version had a dash in the name which was stored
            on disk as an underscore. Eg:

              hello-1.2-3.tar.gz  ->  hello-1.2_3.tar.gz

            In this case the Registration entry won't match the inferred version
            data for the file.
        """
        mapp2 = impexp.import_testdata("dashes_v1")
        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage("user1/dev")
            verdata = stage.get_versiondata_perstage("hello", "1.2-3")
            assert verdata["version"] == "1.2-3"

    def test_user_no_index_login_works(self, impexp):
        mapp1 = impexp.mapp1
        mapp1.create_and_login_user("exp", "pass")
        impexp.export()
        mapp2 = impexp.new_import()
        mapp2.login("exp", "pass")

    @pytest.mark.slow
    def test_docs_are_preserved(self, impexp):
        from time import sleep
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        mapp1.set_versiondata({"name": "hello", "version": "1.0"})
        content = zip_dict({"index.html": "<html/>"})
        mapp1.upload_doc("hello.zip", content, "hello", "")
        with mapp1.xom.keyfs.read_transaction():
            stage = mapp1.xom.model.getstage(api.stagename)
            link = stage.get_doczip_link("hello", "1.0")
            last_modified = link.entry.last_modified
            (log,) = link.get_logs()
            what = log["what"]
            when = log["when"]
            who = log["who"]
            assert what == "upload"
            assert who == api.user
        sleep(1.5)
        impexp.export()
        mapp2 = impexp.new_import()
        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            link = stage.get_doczip_link("hello", "1.0")
            assert link.entry.last_modified == last_modified
            (log,) = link.get_logs()
            assert log["what"] == what
            assert log["when"] == when
            assert log["who"] == who
            doczip = stage.get_doczip("hello", "1.0")
            archive = Archive(BytesIO(doczip))
            assert 'index.html' in archive.namelist()
            assert archive.read("index.html").decode('utf-8') == "<html/>"

    def test_name_mangling_relates_to_issue132(self, impexp):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        content = b'content'
        mapp1.upload_file_pypi("he-llo-1.0.tar.gz", content, "he_llo", "1.0")
        mapp1.upload_file_pypi("he_llo-1.1.whl", content, "he-llo", "1.1")

        impexp.export()

        mapp2 = impexp.new_import()

        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            verdata = stage.get_versiondata_perstage("he_llo", "1.0")
            assert verdata["version"] == "1.0"
            verdata = stage.get_versiondata_perstage("he_llo", "1.1")
            assert verdata["version"] == "1.1"

            links = stage.get_releaselinks("he_llo")
            assert len(links) == 2
            links = stage.get_releaselinks("he-llo")
            assert len(links) == 2

    @pytest.mark.storage_with_filesystem
    @pytest.mark.skipif(not hasattr(os, 'link'),
                        reason="OS doesn't support hard links")
    def test_export_hard_links(self, makeimpexp):
        impexp = makeimpexp(options=('--hard-links',))
        mapp1 = impexp.mapp1
        files_path = mapp1.xom.config.server_path / "+files"
        api = mapp1.create_and_use()
        content = b'content'
        r = mapp1.upload_file_pypi("he-llo-1.0.tar.gz", content, "he_llo", "1.0")
        targz_links = files_path.joinpath(URL(r.file_url).path[1:]).stat().st_nlink
        content = zip_dict({"index.html": "<html/>"})
        r = mapp1.upload_doc("he-llo.zip", content, "he-llo", "")
        doczip_path = files_path.joinpath(URL(r.file_url).path[1:]).with_name(
            "he-llo-1.0.doc.zip"
        )
        doczip_links = doczip_path.stat().st_nlink

        # export the data
        impexp.export()

        # check the number of links of the files in the exported data
        assert impexp.exportdir.joinpath(
            'dataindex.json').stat().st_nlink == 1
        assert impexp.exportdir.joinpath(
            "user1", "dev", "he-llo-1.0.doc.zip"
        ).stat().st_nlink == (doczip_links + 1)
        assert impexp.exportdir.joinpath(
            "user1", "dev", "he-llo", "1.0", "he-llo-1.0.tar.gz"
        ).stat().st_nlink == (targz_links + 1)

        # now import the data
        mapp2 = impexp.new_import()

        # and check that the files have the expected content
        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            verdata = stage.get_versiondata_perstage("he_llo", "1.0")
            assert verdata["version"] == "1.0"
            (link,) = stage.get_releaselinks("he_llo")
            assert link.entry.file_get_content() == b'content'
            doczip = stage.get_doczip("he_llo", "1.0")
            archive = Archive(BytesIO(doczip))
            assert 'index.html' in archive.namelist()
            assert archive.read("index.html").decode('utf-8') == "<html/>"

    @pytest.mark.storage_with_filesystem
    @pytest.mark.skipif(not hasattr(os, 'link'),
                        reason="OS doesn't support hard links")
    def test_import_hard_links(self, makeimpexp):
        impexp = makeimpexp()
        mapp1 = impexp.mapp1
        files_path = mapp1.xom.config.server_path / "+files"
        api = mapp1.create_and_use()
        content = b'content'
        r = mapp1.upload_file_pypi("he-llo-1.0.tar.gz", content, "he_llo", "1.0")
        targz_links = files_path.joinpath(URL(r.file_url).path[1:]).stat().st_nlink
        content = zip_dict({"index.html": "<html/>"})
        r = mapp1.upload_doc("he-llo.zip", content, "he-llo", "")
        doczip_path = files_path.joinpath(URL(r.file_url).path[1:]).with_name(
            "he-llo-1.0.doc.zip"
        )
        doczip_links = doczip_path.stat().st_nlink

        # export the data
        impexp.export()

        # check the number of links of the files in the exported data
        assert impexp.exportdir.joinpath(
            'dataindex.json').stat().st_nlink == 1
        assert (
            impexp.exportdir.joinpath("user1", "dev", "he-llo-1.0.doc.zip")
            .stat()
            .st_nlink
            == 1
        )
        assert impexp.exportdir.joinpath(
            'user1', 'dev', 'he-llo', '1.0', 'he-llo-1.0.tar.gz').stat().st_nlink == 1

        # now import the data
        mapp2 = impexp.new_import(options=('--hard-links',))

        # check that the files have the expected content
        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            verdata = stage.get_versiondata_perstage("he_llo", "1.0")
            assert verdata["version"] == "1.0"
            (link,) = stage.get_releaselinks("he_llo")
            assert link.entry.file_get_content() == b'content'
            assert os.stat(link.entry.file_os_path()).st_nlink == (targz_links + 1)
            doczip = stage.get_doczip("he_llo", "1.0")
            archive = Archive(BytesIO(doczip))
            assert 'index.html' in archive.namelist()
            assert archive.read("index.html").decode('utf-8') == "<html/>"

        # and the exported files should now have additional links
        assert impexp.exportdir.joinpath(
            'dataindex.json').stat().st_nlink == 1
        assert impexp.exportdir.joinpath(
            "user1", "dev", "he-llo-1.0.doc.zip"
        ).stat().st_nlink == (doczip_links + 1)
        assert impexp.exportdir.joinpath(
            "user1", "dev", "he-llo", "1.0", "he-llo-1.0.tar.gz"
        ).stat().st_nlink == (targz_links + 1)

    def test_uploadtrigger_jenkins_removed_if_not_set(self, impexp):
        mapp1 = impexp.mapp1
        api = mapp1.create_and_use()
        (user, index) = api.stagename.split('/')
        with mapp1.xom.keyfs.write_transaction():
            stage = mapp1.xom.model.getstage(api.stagename)
            with stage.user.key.update() as userconfig:
                ixconfig = userconfig["indexes"][index]
                ixconfig["uploadtrigger_jenkins"] = None
        with mapp1.xom.keyfs.read_transaction():
            stage = mapp1.xom.model.getstage(api.stagename)
            assert "uploadtrigger_jenkins" in stage.ixconfig
            assert stage.ixconfig["uploadtrigger_jenkins"] is None

        impexp.export()

        mapp2 = impexp.new_import()
        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            assert "uploadtrigger_jenkins" not in stage.ixconfig

    def test_plugin_index_config(self, impexp):
        class Plugin:
            @hookimpl
            def devpiserver_indexconfig_defaults(self, index_type):
                return {"foo_plugin": index_type}
        mapp1 = impexp.mapp1
        mapp1.xom.config.pluginmanager.register(Plugin())
        api = mapp1.create_and_use()
        with mapp1.xom.keyfs.read_transaction():
            stage = mapp1.xom.model.getstage(api.stagename)
            assert stage.ixconfig["foo_plugin"] == "stage"

        mapp1.set_indexconfig_option("foo_plugin", "foo")
        with mapp1.xom.keyfs.read_transaction():
            stage = mapp1.xom.model.getstage(api.stagename)
            assert "foo_plugin" in stage.ixconfig
            assert stage.ixconfig["foo_plugin"] == "foo"

        impexp.export()

        mapp2 = impexp.new_import(plugin=Plugin())
        with mapp2.xom.keyfs.read_transaction():
            stage = mapp2.xom.model.getstage(api.stagename)
            assert "foo_plugin" in stage.ixconfig
            assert stage.ixconfig["foo_plugin"] == "foo"

    def test_missing_plugin_index_config(self, impexp):
        class Plugin:
            @hookimpl
            def devpiserver_indexconfig_defaults(self, index_type):
                return {"foo_plugin": index_type}
        mapp1 = impexp.mapp1
        mapp1.xom.config.pluginmanager.register(Plugin())

        api1 = mapp1.create_and_use()
        with mapp1.xom.keyfs.read_transaction():
            stage1 = mapp1.xom.model.getstage(api1.stagename)
            assert stage1.ixconfig["foo_plugin"] == "stage"

        mapp1.set_indexconfig_option("foo_plugin", "foo")
        with mapp1.xom.keyfs.read_transaction():
            stage1 = mapp1.xom.model.getstage(api1.stagename)
            assert "foo_plugin" in stage1.ixconfig
            assert stage1.ixconfig["foo_plugin"] == "foo"

        mapp1.login("root", "")
        mapp1.set_indexconfig_option("foo_plugin", "bar", "root/pypi")

        impexp.export()

        # now import without the plugin, the data should be preserved
        mapp2 = impexp.new_import()
        with mapp2.xom.keyfs.read_transaction():
            stage1 = mapp2.xom.model.getstage(api1.stagename)
            assert "foo_plugin" in stage1.ixconfig
            assert stage1.ixconfig["foo_plugin"] == "foo"
            stage2 = mapp2.xom.model.getstage("root/pypi")
            assert "foo_plugin" in stage2.ixconfig
            assert stage2.ixconfig["foo_plugin"] == "bar"

    def test_mirror_settings_preserved(self, http, impexp, pypiurls):
        mapp1 = impexp.mapp1
        indexconfig = dict(
            type="mirror",
            mirror_url="http://localhost:6543/index/",
            mirror_cache_expiry="600")
        api = mapp1.create_and_use(indexconfig=indexconfig)

        impexp.export()

        http.mockresponse(pypiurls.simple, code=200, text="")
        http.mockresponse(indexconfig["mirror_url"], code=200, text="")

        mapp2 = impexp.new_import()
        result = mapp2.getjson(api.index)
        assert result["type"] == "indexconfig"
        assert result["result"] == dict(
            type="mirror",
            volatile=True,
            mirror_url="http://localhost:6543/index/",
            mirror_cache_expiry=600,
            projects=[])

    def test_no_mirror_releases_touched(self, http, impexp, pypiurls):
        mapp1 = impexp.mapp1
        indexconfig = dict(
            type="mirror",
            mirror_url="http://localhost:6543/index/")
        api = mapp1.create_and_use(indexconfig=indexconfig)

        http.mockresponse(pypiurls.simple, code=200, text='<a href="pytest">pytest</a>')
        http.mockresponse(
            indexconfig["mirror_url"], code=200, text='<a href="devpi">devpi</a>'
        )

        impexp.export()

        assert [x.name for x in impexp.exportdir.iterdir()] == ['dataindex.json']

        http.mockresponse(pypiurls.simple, code=200, text="")
        http.mockresponse(indexconfig["mirror_url"], code=200, text="")

        mapp2 = impexp.new_import()
        result = mapp2.getjson(api.index)
        assert result["type"] == "indexconfig"
        assert result["result"] == dict(
            type="mirror",
            volatile=True,
            mirror_url="http://localhost:6543/index/",
            projects=[])
