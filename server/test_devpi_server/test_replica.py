from devpi_server.filestore import get_hashes
from devpi_server.fileutil import LoadError
from devpi_server.fileutil import dumps
from devpi_server.fileutil import loads
from devpi_server.keyfs import MissingFileException
from devpi_server.keyfs_types import FilePathInfo
from devpi_server.keyfs_types import RelPath
from devpi_server.log import thread_pop_log
from devpi_server.log import thread_push_log
from devpi_server.log import threadlog
from devpi_server.replica import H_EXPECTED_MASTER_ID
from devpi_server.replica import H_EXPECTED_PRIMARY_ID
from devpi_server.replica import H_MASTER_UUID
from devpi_server.replica import H_PRIMARY_UUID
from devpi_server.replica import H_REPLICA_OUTSIDE_URL
from devpi_server.replica import H_REPLICA_UUID
from devpi_server.replica import PrimaryChangelogRequest
from devpi_server.replica import proxy_view_to_primary
from devpi_server.views import iter_remote_file_replica
from pyramid.httpexceptions import HTTPNotFound
import os
import pytest


pytestmark = [pytest.mark.notransaction]


@pytest.fixture
def auth_serializer(xom):
    import itsdangerous

    return itsdangerous.TimedSerializer(
        xom.config.get_replica_secret())


@pytest.fixture
def replica_pypistage(devpiserver_makepypistage, replica_xom):
    return devpiserver_makepypistage(replica_xom)


@pytest.fixture
def testapp(testapp):
    testapp.xom.config.nodeinfo["role"] = "primary"
    assert testapp.xom.config.role == "primary"
    primary_uuid = testapp.xom.config.get_primary_uuid()
    assert primary_uuid
    testapp.set_header_default(H_EXPECTED_MASTER_ID, primary_uuid)
    testapp.set_header_default(H_EXPECTED_PRIMARY_ID, primary_uuid)
    return testapp


class TestChangelog:
    replica_uuid = "111"
    replica_url = "http://qwe"

    @pytest.fixture(params=[False, True])
    def reqchangelog(self, request, auth_serializer, testapp):
        def reqchangelog(serial):
            token = auth_serializer.dumps(self.replica_uuid)
            req_headers = {H_REPLICA_UUID: self.replica_uuid,
                           H_REPLICA_OUTSIDE_URL: self.replica_url,
                           'Authorization': 'Bearer %s' % token}
            url = "/+changelog/%s" % serial
            use_multi_endpoint = request.param
            if use_multi_endpoint:
                url = url + "-"
            return testapp.get(url, expect_errors=False, headers=req_headers)
        return reqchangelog

    def get_latest_serial(self, testapp):
        r = testapp.get("/+api", expect_errors=False)
        return int(r.headers["X-DEVPI-SERIAL"])

    def test_accept_header(self, auth_serializer, testapp):
        from devpi_server.replica import REPLICA_ACCEPT_STREAMING
        from devpi_server.replica import REPLICA_CONTENT_TYPE

        token = auth_serializer.dumps(self.replica_uuid)
        r = testapp.get(
            "/+changelog/0",
            headers={
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == "application/octet-stream"
        r = testapp.get(
            "/+changelog/0",
            headers={
                "Accept": "foo",
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == "application/octet-stream"
        r = testapp.get(
            "/+changelog/0",
            headers={
                "Accept": "foo/bar",
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == "application/octet-stream"
        r = testapp.get(
            "/+changelog/0",
            headers={
                "Accept": REPLICA_CONTENT_TYPE,
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == "application/octet-stream"
        r = testapp.get(
            "/+changelog/0",
            headers={
                "Accept": REPLICA_ACCEPT_STREAMING,
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == "application/octet-stream"

    def test_get_latest_serial(self, testapp, mapp):
        latest_serial = self.get_latest_serial(testapp)
        assert latest_serial >= -1
        mapp.create_user("hello", "pass")
        assert self.get_latest_serial(testapp) == latest_serial + 1

    @pytest.mark.usefixtures("noiter")
    def test_get_since(self, testapp, mapp, reqchangelog):
        mapp.create_user("this", password="p")
        latest_serial = self.get_latest_serial(testapp)
        r = reqchangelog(latest_serial)
        assert r.headers['X-DEVPI-SERIAL'] == str(latest_serial)
        body = b''.join(r.app_iter)
        data = loads(body)
        assert "this" in str(data)

    @pytest.mark.usefixtures("noiter")
    def test_wait_entry_fails(self, testapp, mapp, monkeypatch, reqchangelog):
        mapp.create_user("this", password="p")
        latest_serial = self.get_latest_serial(testapp)
        monkeypatch.setattr(PrimaryChangelogRequest, "MAX_REPLICA_BLOCK_TIME", 0.01)
        r = reqchangelog(latest_serial + 1)
        assert r.status_code == 202
        assert int(r.headers["X-DEVPI-SERIAL"]) == latest_serial

    def test_wait_serial_succeeds(self, blank_request, xom, mapp):
        mapp.create_user("this", password="p")
        req = blank_request()
        req.registry = {"xom": xom}
        mcr = PrimaryChangelogRequest(req)
        with xom.keyfs.read_transaction():
            with pytest.raises(HTTPNotFound):
                mcr._wait_for_serial(xom.keyfs.get_current_serial() + 10)
            serial = mcr._wait_for_serial(xom.keyfs.get_current_serial())
        assert serial == 1

    def test_anonymous_access(self, testapp):
        r = testapp.xget(
            403,
            "/+changelog/0",
            headers={
                H_EXPECTED_MASTER_ID: "",
            },
        )
        assert "Replication endpoint requires a replica identity." in r.text
        r = testapp.xget(
            403,
            "/+changelog/0",
            headers={
                H_EXPECTED_PRIMARY_ID: "",
            },
        )
        assert "Replication endpoint requires a replica identity." in r.text

    def test_primary_id_mismatch(self, auth_serializer, testapp):
        token = auth_serializer.dumps(self.replica_uuid)
        testapp.xget(400, "/+changelog/0", headers={
            H_REPLICA_UUID: self.replica_uuid,
            H_EXPECTED_MASTER_ID: "123",
            H_EXPECTED_PRIMARY_ID: "123",
            'Authorization': 'Bearer %s' % token})
        r = testapp.xget(200, "/+changelog/0", headers={
            H_REPLICA_UUID: self.replica_uuid,
            H_EXPECTED_MASTER_ID: '',
            H_EXPECTED_PRIMARY_ID: '',
            'Authorization': 'Bearer %s' % token})
        assert r.headers[H_MASTER_UUID]
        assert r.headers[H_PRIMARY_UUID]
        del testapp.headers[H_EXPECTED_MASTER_ID]
        del testapp.headers[H_EXPECTED_PRIMARY_ID]
        testapp.xget(400, "/+changelog/0")


class TestMultiChangelog:
    replica_uuid = "111"
    replica_url = "http://qwe"

    @pytest.fixture
    def reqchangelogs(self, auth_serializer, testapp):
        def reqchangelogs(serial):
            token = auth_serializer.dumps(self.replica_uuid)
            req_headers = {H_REPLICA_UUID: self.replica_uuid,
                           H_REPLICA_OUTSIDE_URL: self.replica_url,
                           'Authorization': 'Bearer %s' % token}
            url = "/+changelog/%s-" % serial
            return testapp.get(url, expect_errors=False, headers=req_headers)
        return reqchangelogs

    def get_latest_serial(self, testapp):
        r = testapp.get("/+api", expect_errors=False)
        return int(r.headers["X-DEVPI-SERIAL"])

    def test_accept_header(self, auth_serializer, testapp):
        from devpi_server.replica import REPLICA_ACCEPT_STREAMING
        from devpi_server.replica import REPLICA_CONTENT_TYPE

        token = auth_serializer.dumps(self.replica_uuid)
        r = testapp.get(
            "/+changelog/0-",
            headers={
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == "application/octet-stream"
        r = testapp.get(
            "/+changelog/0-",
            headers={
                "Accept": "foo",
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == "application/octet-stream"
        r = testapp.get(
            "/+changelog/0-",
            headers={
                "Accept": "foo/bar",
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == "application/octet-stream"
        r = testapp.get(
            "/+changelog/0-",
            headers={
                "Accept": REPLICA_CONTENT_TYPE,
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == REPLICA_CONTENT_TYPE
        r = testapp.get(
            "/+changelog/0-",
            headers={
                "Accept": REPLICA_ACCEPT_STREAMING,
                H_REPLICA_UUID: self.replica_uuid,
                "Authorization": "Bearer %s" % token,
            },
        )
        assert r.content_type == REPLICA_CONTENT_TYPE

    @pytest.mark.usefixtures("noiter")
    def test_multiple_changes(self, mapp, reqchangelogs, testapp):
        mapp.create_user("this", password="p")
        mapp.create_user("that", password="p")
        latest_serial = self.get_latest_serial(testapp)
        assert latest_serial > 1
        r = reqchangelogs(0)
        assert int(r.headers['X-DEVPI-SERIAL']) == latest_serial
        body = b''.join(r.app_iter)
        data = loads(body)
        assert isinstance(data, list)
        assert len(data) == (latest_serial + 1)
        assert "this/.config" in str(data[-2])
        assert "that/.config" in str(data[-1])

    @pytest.mark.usefixtures("noiter")
    def test_size_limit(self, mapp, monkeypatch, reqchangelogs, testapp):
        monkeypatch.setattr(PrimaryChangelogRequest, "MAX_REPLICA_CHANGES_SIZE", 1024)
        mapp.create_and_login_user("this", password="p")
        for i in range(10):
            mapp.create_index("this/dev%s" % i)
        latest_serial = self.get_latest_serial(testapp)
        assert latest_serial > 1
        r = reqchangelogs(0)
        body = b''.join(r.app_iter)
        data = loads(body)
        assert isinstance(data, list)
        assert len(data) < latest_serial


def get_raw_changelog_entry(xom, serial):
    with xom.keyfs._storage.get_connection() as conn:
        return conn.get_raw_changelog_entry(serial)


class TestReplicaThread:
    @pytest.fixture
    def rt(self, makexom):
        xom = makexom(["--primary-url=http://localhost"])
        return xom.replica_thread

    @pytest.fixture
    def mockchangelog(self, http, monkeypatch, rt):
        monkeypatch.setattr(rt, "http", http)

        def mockchangelog(num, code, data=b'',
                          uuid="123", headers=None):
            if headers is None:
                headers = {}
            headers = {k.lower(): v for k, v in headers.items()}
            if uuid is not None:
                headers.setdefault(H_MASTER_UUID.lower(), uuid)
                headers.setdefault(H_PRIMARY_UUID.lower(), uuid)
            headers.setdefault("x-devpi-serial", str(2))
            if headers["x-devpi-serial"] is None:
                del headers["x-devpi-serial"]
            url = f"http://localhost/+changelog/{num}-"
            if num == 0:
                url = url + '?initial_fetch'
            try:
                data = loads(data)
                data = dumps([(num, data[0])])
            except (EOFError, LoadError):
                pass
            rt.http.mockresponse(url, code=code, content=data, headers=headers)

        return mockchangelog

    def test_fetch_accept(self, makexom, mock, monkeypatch):
        from devpi_server.replica import REPLICA_CONTENT_TYPE
        from webob.acceptparse import create_accept_header

        xom = makexom(["--primary-url=http://localhost"])
        rt = xom.replica_thread
        stream = mock.Mock()
        monkeypatch.setattr(rt.http, "stream", stream)
        monkeypatch.setattr(rt.thread, "sleep", lambda _x: 0 / 0)
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert stream.called
        (call,) = stream.call_args_list
        accept = create_accept_header(call.kwargs["extra_headers"]["Accept"])
        assert REPLICA_CONTENT_TYPE in accept

    def test_fetch_accept_no_streaming(self, makexom, mock, monkeypatch):
        xom = makexom(["--primary-url=http://localhost", "--no-replica-streaming"])
        rt = xom.replica_thread
        stream = mock.Mock()
        monkeypatch.setattr(rt.http, "stream", stream)
        monkeypatch.setattr(rt.thread, "sleep", lambda _x: 0 / 0)
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert stream.called
        (call,) = stream.call_args_list
        assert "Accept" not in call.kwargs["extra_headers"]

    def test_thread_run_fail(self, rt, mockchangelog, caplog):
        rt.thread.sleep = lambda _x: 0 / 0
        mockchangelog(0, code=404)
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("404.*failed fetching*")

    def test_thread_run_decode_error(self, rt, mockchangelog, caplog):
        rt.thread.sleep = lambda _x: 0 / 0
        mockchangelog(0, code=200, data=b'qwelk')
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("could not process")

    def test_thread_run_recovers_from_error(
        self, mock, rt, mockchangelog, monkeypatch, caplog, xom
    ):
        # setup a regular request
        data = get_raw_changelog_entry(xom, 0)
        mockchangelog(0, code=200, data=data)
        # get the result
        orig_req = rt.http.url2response["http://localhost/+changelog/0-?initial_fetch"]
        # setup so the first attempt fails, then the second succeeds
        url2response = mock.Mock()
        monkeypatch.setattr(rt.http, "url2response", url2response)
        url2response.get.side_effect = [OSError(), orig_req]
        sleep = mock.Mock()
        monkeypatch.setattr(rt.thread, "sleep", sleep)
        sleep.side_effect = [
            # 1. sleep
            0,
            # 2. raise exception to get into exception part of while loop
            ZeroDivisionError(),
            # 3. kill the thread
            ZeroDivisionError(),
        ]
        # run
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        msgs = [
            x.msg
            for x in caplog.getrecords(r"\[REP\].*http://localhost/\+changelog/0-")
        ]
        assert msgs == [
            "[REP] fetching %s",
            "[REP] error fetching %s: %s",
            "[REP] fetching %s",
            "[REP] returning %s",  # from MockHTTPClient.__call__
        ]

    def test_thread_run_ok(self, rt, mockchangelog, caplog, xom):
        rt.thread.sleep = lambda *_x: 0 / 0
        data = get_raw_changelog_entry(xom, 0)
        mockchangelog(0, code=200, data=data)
        mockchangelog(1, code=404, data=data)
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("committed")

    def test_thread_run_no_uuid(self, rt, mockchangelog, caplog):
        rt.thread.sleep = lambda _x: 0 / 0
        mockchangelog(0, code=200, data=b'123', uuid=None)
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("remote.*no.*UUID")

    def test_thread_run_ok_uuid_change(self, rt, mockchangelog, caplog, xom, monkeypatch):
        monkeypatch.setattr("os._exit", lambda n: 0/0)
        rt.thread.sleep = lambda *_x: 0 / 0
        data = get_raw_changelog_entry(xom, 0)
        mockchangelog(0, code=200, data=data)
        mockchangelog(1, code=200, data=data, uuid="001")
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("primary UUID.*001.*does not match")

    def test_thread_run_ok_uuid_change_master(self, rt, mockchangelog, caplog, xom, monkeypatch):
        monkeypatch.setattr("os._exit", lambda _n: 0 / 0)
        rt.thread.sleep = lambda *_x: 0 / 0
        data = get_raw_changelog_entry(xom, 0)
        mockchangelog(0, code=200, data=data)
        mockchangelog(
            1, code=200, data=data, uuid=None,
            headers={"x-devpi-master-uuid": "001"})
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("primary UUID.*001.*does not match")

    def test_thread_run_ok_uuid_change_master_differs(self, rt, mockchangelog, caplog, xom, monkeypatch):
        monkeypatch.setattr("os._exit", lambda _n: 0 / 0)
        rt.thread.sleep = lambda *_x: 0 / 0
        data = get_raw_changelog_entry(xom, 0)
        mockchangelog(0, code=200, data=data)
        mockchangelog(
            1, code=200, data=data,
            headers={"x-devpi-master-uuid": "001"})
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("remote has differing values for.*UUID.*001.*")

    def test_thread_run_ok_uuid_change_primary(self, rt, mockchangelog, caplog, xom, monkeypatch):
        monkeypatch.setattr("os._exit", lambda _n: 0 / 0)
        rt.thread.sleep = lambda *_x: 0 / 0
        data = get_raw_changelog_entry(xom, 0)
        mockchangelog(0, code=200, data=data)
        mockchangelog(
            1, code=200, data=data, uuid=None,
            headers={"x-devpi-primary-uuid": "001"})
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("primary UUID.*001.*does not match")

    def test_thread_run_serial_mismatch(self, rt, mockchangelog, caplog, xom, monkeypatch):
        monkeypatch.setattr("os._exit", lambda n: 0/0)
        rt.thread.sleep = lambda *_x: 0 / 0

        # we need to have at least two commits
        with xom.keyfs.write_transaction():
            xom.model.create_user("qlwkej", "qwe")

        data = get_raw_changelog_entry(xom, 0)
        mockchangelog(0, code=200, data=data)
        data = get_raw_changelog_entry(xom, 1)
        mockchangelog(1, code=200, data=data,
                      headers={"x-devpi-serial": "0"})
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords(
            "Got serial 0 from primary which is smaller than last recorded serial")

    def test_thread_run_invalid_serial(self, rt, mockchangelog, caplog, xom, monkeypatch):
        monkeypatch.setattr("os._exit", lambda n: 0/0)
        rt.thread.sleep = lambda *_x: 0 / 0
        data = get_raw_changelog_entry(xom, 0)
        assert data
        mockchangelog(0, code=200, data=data)
        data = get_raw_changelog_entry(xom, 1)
        mockchangelog(1, code=200, data=data,
                      headers={"x-devpi-serial": "foo"})
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("error fetching.*invalid literal for int")

    def test_thread_run_missing_serial(self, rt, mockchangelog, caplog, xom, monkeypatch):
        monkeypatch.setattr("os._exit", lambda n: 0/0)
        rt.thread.sleep = lambda *_x: 0 / 0
        data = get_raw_changelog_entry(xom, 0)
        mockchangelog(0, code=200, data=data)
        data = get_raw_changelog_entry(xom, 1)
        mockchangelog(1, code=200, data=data,
                      headers={"x-devpi-serial": None})
        with pytest.raises(ZeroDivisionError):
            rt.thread_run()
        assert caplog.getrecords("error fetching.*X-DEVPI-SERIAL")

    @pytest.mark.slow
    def test_thread_run_try_again(self, rt, mockchangelog, caplog):
        l = [1]

        def exit_if_shutdown():
            l.pop()

        rt.thread.exit_if_shutdown = exit_if_shutdown
        mockchangelog(0, code=202)
        with pytest.raises(IndexError):
            rt.thread_run()
        assert caplog.getrecords("trying again")


def test_clean_request_headers(blank_request):
    from devpi_server.replica import clean_request_headers
    request = blank_request()
    request.headers['Foo'] = 'bar'
    assert 'host' in request.headers
    assert 'foo' in request.headers
    headers = clean_request_headers(request)
    assert 'host' not in headers
    assert 'foo' in headers


def test_clean_response_headers(mock):
    from devpi_server.replica import clean_response_headers
    response = mock.Mock()
    response.headers = dict(foo='bar')
    # make sure the result is a case insensitive header dict
    headers = clean_response_headers(response)
    assert 'foo' in headers
    assert 'FOO' in headers
    assert 'bar' not in headers
    headers['egg'] = 'ham'
    assert 'egg' in headers
    assert 'EGG' in headers


class TestProxyViewToMaster:
    def test_write_proxies(self, makexom, blank_request, monkeypatch):
        xom = makexom(["--primary-url", "http://localhost"])
        monkeypatch.setattr(xom, "_http", xom.http)
        xom.http.mockresponse(
            "http://localhost/blankpath", content=b"", headers={"X-DEVPI-SERIAL": "10"}
        )
        l = []
        monkeypatch.setattr(xom.keyfs, "wait_tx_serial",
                            lambda x: l.append(x))
        request = blank_request(method="PUT")
        request.registry = dict(xom=xom)
        response = proxy_view_to_primary(None, request)
        # exhaust app_iter to close the proxied response
        list(response.app_iter)
        assert response.headers.get("X-DEVPI-SERIAL") == "10"
        assert l == [10]

    def test_preserve_reason(self, makexom, blank_request, monkeypatch):
        xom = makexom(["--primary-url", "http://localhost"])
        monkeypatch.setattr(xom, "_http", xom.http)
        xom.http.mockresponse(
            "http://localhost/blankpath",
            reason="GOOD",
            content=b"",
            headers={"X-DEVPI-SERIAL": "10"},
        )
        l = []
        monkeypatch.setattr(xom.keyfs, "wait_tx_serial",
                            lambda x: l.append(x))
        request = blank_request(method="PUT")
        request.registry = dict(xom=xom)
        response = proxy_view_to_primary(None, request)
        # exhaust app_iter to close the proxied response
        list(response.app_iter)
        assert response.status == "200 GOOD"

    def test_write_proxies_redirect(self, makexom, blank_request, monkeypatch):
        xom = makexom(["--primary-url", "http://localhost",
                       "--outside-url=http://my.domain"])
        monkeypatch.setattr(xom, "_http", xom.http)
        xom.http.mockresponse(
            "http://localhost/blankpath",
            code=302,
            content=b"",
            headers={"X-DEVPI-SERIAL": "10", "location": "http://localhost/hello"},
        )
        l = []
        monkeypatch.setattr(xom.keyfs, "wait_tx_serial",
                            lambda x: l.append(x))
        # normally the app is wrapped by OutsideURLMiddleware, since this is
        # not the case here, we have to set the host explicitly
        request = blank_request(method="PUT", headers=dict(host='my.domain'))
        request.registry = dict(xom=xom)
        response = proxy_view_to_primary(None, request)
        # exhaust app_iter to close the proxied response
        list(response.app_iter)
        assert response.headers.get("X-DEVPI-SERIAL") == "10"
        assert response.headers.get("location") == "http://my.domain/hello"
        assert l == [10]

    def test_hop_headers(self, makexom, blank_request, monkeypatch):
        xom = makexom(["--primary-url", "http://localhost"])
        monkeypatch.setattr(xom, "_http", xom.http)
        xom.http.mockresponse(
            "http://localhost/blankpath",
            code=200,
            content=b"",
            headers={
                "Connection": "Keep-Alive, Foo",
                "Foo": "abc",
                "Keep-Alive": "timeout=30",
                "X-DEVPI-SERIAL": "0",
            },
        )
        monkeypatch.setattr(xom.keyfs, "wait_tx_serial",
                            lambda x: x)
        request = blank_request(method="PUT")
        request.registry = dict(xom=xom)
        response = proxy_view_to_primary(None, request)
        # exhaust app_iter to close the proxied response
        list(response.app_iter)
        assert 'connection' not in response.headers
        assert 'foo' not in response.headers
        assert 'keep-alive' not in response.headers


def replay(xom, replica_xom, events=True):
    if replica_xom.replica_thread.replica_metadata_in_sync_at is None:
        # allow on_import to run right away, so we don't need to rely
        # on the initial import thread for tests
        replica_xom.replica_thread.replica_metadata_in_sync_at = 0

    threadlog.info("test: replaying replica")
    for serial in range(replica_xom.keyfs.get_next_serial(),
                        xom.keyfs.get_next_serial()):
        if serial == -1:
            continue
        with xom.keyfs._storage.get_connection() as conn:
            change_entry = conn.get_changes(serial)
        threadlog.info("test: importing to replica %s", serial)
        replica_xom.keyfs.import_changes(serial, change_entry)
    replica_xom.replica_thread.wait()

    # replay notifications
    if events:
        noti_thread = replica_xom.keyfs.notifier
        event_serial = noti_thread.read_event_serial()
        thread_push_log("NOTI")
        while event_serial < replica_xom.keyfs.get_current_serial():
            event_serial += 1
            noti_thread._execute_hooks(event_serial, threadlog, raising=True)
            noti_thread.write_event_serial(event_serial)
        thread_pop_log("NOTI")


@pytest.fixture
def make_replica_xom(http, makexom, monkeypatch, secretfile):
    def make_replica_xom(options=(), *, mock_frt_http=False):
        replica_xom = makexom([
            "--primary-url", "http://localhost",
            "--file-replication-threads", "1",
            "--secretfile", secretfile] + list(options))
        # shorten error delay for tests
        replica_xom.replica_thread.shared_data.ERROR_QUEUE_MAX_DELAY = 0.1
        (replica_xom.frt,) = replica_xom.replica_thread.file_replication_threads
        if mock_frt_http:
            monkeypatch.setattr(replica_xom.frt, "http", http)
        replica_xom.thread_pool.start_one(replica_xom.frt)
        return replica_xom
    return make_replica_xom


class TestSkipIndexes:
    def test_skip_indexes_option(self, make_replica_xom):
        from devpi_server.main import Fatal

        replica_xom = make_replica_xom(
            options=["--file-replication-skip-indexes", "mirror, root/pypi"]
        )
        assert replica_xom.config.file_replication_skip_indexes == {
            "mirror",
            "root/pypi",
        }
        with pytest.raises(Fatal, match="or a comma"):
            make_replica_xom(
                options=["--file-replication-skip-indexes", "all, root/pypi"]
            )

    def test_skip_all_indexes(self, caplog, mapp, make_replica_xom, xom):
        # prepare data on primary
        mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        replica_xom = make_replica_xom(
            options=["--file-replication-skip-indexes", "all"]
        )
        assert replica_xom.config.file_replication_skip_indexes == {"all"}
        caplog.clear()
        replay(xom, replica_xom, events=False)
        replica_xom.replica_thread.wait()
        (record,) = caplog.getrecords("Skipping")
        assert "because 'all' in" in record.message

    def test_skip_indexes_by_name(self, caplog, mapp, make_replica_xom, xom):
        # prepare data on primary
        mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        replica_xom = make_replica_xom(
            options=["--file-replication-skip-indexes", mapp.api.stagename]
        )
        assert replica_xom.config.file_replication_skip_indexes == {mapp.api.stagename}
        caplog.clear()
        replay(xom, replica_xom, events=False)
        replica_xom.replica_thread.wait()
        (record,) = caplog.getrecords("Skipping")
        assert f"because {mapp.api.stagename!r} in" in record.message

    def test_skip_indexes_by_type(self, caplog, mapp, make_replica_xom, xom):
        # prepare data on primary
        mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        replica_xom = make_replica_xom(
            options=["--file-replication-skip-indexes", "stage"]
        )
        assert replica_xom.config.file_replication_skip_indexes == {"stage"}
        caplog.clear()
        replay(xom, replica_xom, events=False)
        replica_xom.replica_thread.wait()
        (record,) = caplog.getrecords("Skipping")
        assert "because <IndexType 'stage'> in" in record.message


class TestUseExistingFiles:
    def test_missing_search_path(self, make_replica_xom, tmpdir):
        from devpi_server.main import Fatal
        existing_base = tmpdir.join('existing')
        with pytest.raises(Fatal, match="search path for existing replica files doesn't exist"):
            make_replica_xom(options=[
                '--replica-file-search-path', existing_base.strpath])

    @pytest.mark.parametrize('additional_path', [None, '+files'])
    def test_use_existing_files(self, additional_path, caplog, make_replica_xom, mapp, tmpdir, xom):
        # this will be the folder to find existing files in the replica
        existing_base = tmpdir.join('existing').ensure_dir()
        # prepare data on primary
        mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        # get the path of the release
        (path,) = mapp.get_release_paths('hello')
        # create the file
        existing_path = existing_base
        if additional_path:
            existing_path = existing_path.join(additional_path)
        existing_path = existing_path.join(path)
        existing_path.dirpath().ensure_dir()
        existing_path.write_binary(content1)
        # create the replica with the path to existing files
        replica_xom = make_replica_xom(options=[
            '--replica-file-search-path', existing_base.strpath])
        # now sync the replica, if the file is not found there will be an error
        # because httpget is mocked
        caplog.clear()
        replay(xom, replica_xom, events=False)
        replica_xom.replica_thread.wait()
        assert len(caplog.getrecords('checking existing file')) == 1

    def test_use_existing_files_export_layout(self, caplog, make_replica_xom, mapp, tmpdir, xom):
        # this will be the folder to find existing files in the replica
        existing_base = tmpdir.join('existing').ensure_dir()
        # prepare data on primary
        mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        # get the path of the release in export layout
        existing_path = existing_base.join(
            mapp.api.stagename, "hello", "1.0", "hello-1.0.zip")
        # create the file
        existing_path.dirpath().ensure_dir()
        existing_path.write_binary(content1)
        # create the replica with the path to existing files
        replica_xom = make_replica_xom(options=[
            '--replica-file-search-path', existing_base.strpath])
        # now sync the replica, if the file is not found there will be an error
        # because httpget is mocked
        caplog.clear()
        replay(xom, replica_xom, events=False)
        replica_xom.replica_thread.wait()
        assert len(caplog.getrecords('checking existing file')) == 1

    @pytest.mark.storage_with_filesystem
    @pytest.mark.skipif(not hasattr(os, 'link'),
                        reason="OS doesn't support hard links")
    def test_hardlink(self, caplog, make_replica_xom, mapp, tmpdir, xom):
        # this will be the folder to find existing files in the replica
        existing_base = tmpdir.join('existing').ensure_dir()
        # prepare data on primary
        mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        # get the path of the release
        (path,) = mapp.get_release_paths('hello')
        # create the file
        existing_path = existing_base.join(path)
        existing_path.dirpath().ensure_dir()
        existing_path.write_binary(content1)
        assert existing_path.stat().nlink == 1
        # create the replica with the path to existing files and using hard links
        replica_xom = make_replica_xom(options=[
            '--replica-file-search-path', existing_base.strpath,
            '--hard-links'])
        # now sync the replica, if the file is not found there will be an error
        # because httpget is mocked
        caplog.clear()
        replay(xom, replica_xom)
        assert len(caplog.getrecords('checking existing file')) == 1
        # check the number of links of the file
        assert existing_path.stat().nlink > 1

    def test_use_existing_files_bad_data(
        self, caplog, make_replica_xom, mapp, tmpdir, xom
    ):
        # this will be the folder to find existing files in the replica
        existing_base = tmpdir.join('existing').ensure_dir()
        # prepare data on primary
        mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        # get the path of the release
        (path,) = mapp.get_release_paths('hello')
        # create the file
        existing_path = existing_base.join(path)
        existing_path.dirpath().ensure_dir()
        bad_data = b"bad_data"
        bad_hashes = get_hashes(bad_data)
        bad_hash_type = bad_hashes.get_default_type()
        bad_hash_value = bad_hashes.get_default_value()
        existing_path.write_binary(bad_data)
        # create the replica with the path to existing files
        replica_xom = make_replica_xom(
            options=["--replica-file-search-path", existing_base.strpath],
            mock_frt_http=True,
        )
        replica_xom.frt.http.mockresponse(f"http://localhost{path}", content=content1)
        # now sync the replica, if the file is not found there will be an error
        # because httpget is mocked
        caplog.clear()
        replay(xom, replica_xom, events=False)
        replica_xom.replica_thread.wait()
        assert len(caplog.getrecords('checking existing file')) == 1
        assert len(caplog.getrecords(
            f'{bad_hash_type} mismatch, got {bad_hash_value}')) == 1
        with replica_xom.keyfs.read_transaction():
            entry = replica_xom.filestore.get_file_entry(path[1:])
            assert entry.file_get_content() == content1

    @pytest.mark.storage_with_filesystem
    @pytest.mark.skipif(not hasattr(os, 'link'),
                        reason="OS doesn't support hard links")
    def test_hardlink_bad_data(self, caplog, make_replica_xom, mapp, tmpdir, xom):
        # this will be the folder to find existing files in the replica
        existing_base = tmpdir.join('existing').ensure_dir()
        # prepare data on primary
        mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        # get the path of the release
        (path,) = mapp.get_release_paths('hello')
        # create the file
        existing_path = existing_base.join(path)
        existing_path.dirpath().ensure_dir()
        bad_data = b"bad_data"
        bad_hashes = get_hashes(bad_data)
        bad_hash_type = bad_hashes.get_default_type()
        bad_hash_value = bad_hashes.get_default_value()
        existing_path.write_binary(bad_data)
        assert existing_path.stat().nlink == 1
        # create the replica with the path to existing files and using hard links
        replica_xom = make_replica_xom(
            options=[
                "--replica-file-search-path",
                existing_base.strpath,
                "--hard-links",
            ],
            mock_frt_http=True,
        )
        replica_xom.frt.http.mockresponse(f"http://localhost{path}", content=content1)
        # now sync the replica, if the file is not found there will be an error
        # because httpget is mocked
        caplog.clear()
        replay(xom, replica_xom)
        assert len(caplog.getrecords('checking existing file')) == 1
        assert len(caplog.getrecords(
            f'{bad_hash_type} mismatch, got {bad_hash_value}')) == 1
        # check the number of links of the file
        assert existing_path.stat().nlink == 1
        with replica_xom.keyfs.read_transaction():
            entry = replica_xom.filestore.get_file_entry(path[1:])
            assert entry.file_get_content() == content1


class TestFileReplication:
    @pytest.fixture
    def replica_xom(self, request, make_replica_xom):
        mock_frt_http = bool(request.node.get_closest_marker("mock_frt_http"))
        return make_replica_xom(mock_frt_http=mock_frt_http)

    def test_no_set_default_indexes(self, replica_xom):
        assert replica_xom.keyfs.get_current_serial() == -1

    def test_nowrite(self, replica_xom):
        with pytest.raises(replica_xom.keyfs.ReadOnly):
            with replica_xom.keyfs.write_transaction():
                pass
        with pytest.raises(replica_xom.keyfs.ReadOnly):
            with replica_xom.keyfs.read_transaction():
                replica_xom.keyfs.restart_as_write_transaction()

    def test_transaction_api(self, replica_xom, xom):
        with xom.keyfs.write_transaction():
            xom.model.create_user("hello", "pass")
        with xom.keyfs.write_transaction():
            xom.model.create_user("world", "pass")

        replay(xom, replica_xom)

        serial = xom.keyfs.get_current_serial() - 1
        with replica_xom.keyfs.read_transaction(at_serial=serial):
            assert not replica_xom.model.get_user("world")
            assert replica_xom.model.get_user("hello")

    @pytest.mark.mock_frt_http
    def test_fetch(self, gen, xom, replica_xom):
        replay(xom, replica_xom)
        content1 = b'hello'
        md5_1 = get_hashes(content1, hash_types=("md5",))
        link = gen.pypi_package_link("pytest-1.8.zip", hash_spec=md5_1.get_spec("md5"))
        with xom.keyfs.write_transaction():
            entry = xom.filestore.maplink(link, "root", "pypi", "pytest")
            assert not entry.file_exists()

        replay(xom, replica_xom)
        with replica_xom.keyfs.read_transaction():
            r_entry = replica_xom.filestore.get_file_entry(entry.relpath)
            assert not r_entry.file_exists()
            assert r_entry.meta

        with xom.keyfs.write_transaction():
            entry.file_set_content(content1, hashes=get_hashes(content1))
            assert entry.file_exists()
            assert entry.last_modified is not None

        # first we try to return something wrong
        primary_url = replica_xom.config.primary_url
        primary_file_path = primary_url.joinpath(entry.relpath).url
        replica_xom.frt.http.mockresponse(primary_file_path, content=b"13")
        replay(xom, replica_xom, events=False)
        replica_xom.replica_thread.wait(error_queue=False)
        replication_errors = replica_xom.replica_thread.shared_data.errors
        assert list(replication_errors.errors.keys()) == [
            'root/pypi/+f/5d4/1402abc4b2a76/pytest-1.8.zip']
        with replica_xom.keyfs.read_transaction():
            assert not r_entry.file_exists()

        # then we try to return the correct thing
        with xom.keyfs.write_transaction():
            # trigger a change
            entry.last_modified = 'Fri, 09 Aug 2019 13:15:02 GMT'
        replica_xom.frt.http.mockresponse(primary_file_path, content=content1)
        replay(xom, replica_xom)
        assert replication_errors.errors == {}
        with replica_xom.keyfs.read_transaction():
            assert r_entry.file_exists()
            assert r_entry.file_get_content() == content1

        # now we produce a delete event
        with xom.keyfs.write_transaction():
            entry.delete()
        replay(xom, replica_xom)
        with replica_xom.keyfs.read_transaction():
            assert not r_entry.file_exists()

    @pytest.mark.mock_frt_http
    def test_fetch_later_deleted(self, caplog, gen, xom, replica_xom):
        replay(xom, replica_xom)
        content1 = b'hello'
        md5_1 = get_hashes(content1, hash_types=("md5",))
        link = gen.pypi_package_link("pytest-1.8.zip", hash_spec=md5_1.get_spec("md5"))
        with xom.keyfs.write_transaction():
            entry = xom.filestore.maplink(link, "root", "pypi", "pytest")
            assert not entry.file_exists()

        primary_url = replica_xom.config.primary_url
        primary_file_path = primary_url.joinpath(entry.relpath).url

        # first we create
        with xom.keyfs.write_transaction():
            entry.file_set_content(content1, hashes=get_hashes(content1))

        # then we delete
        with xom.keyfs.write_transaction():
            entry.file_delete()
            entry.delete()
        with xom.keyfs.read_transaction():
            assert not entry.file_exists()

        # and simulate what the primary will respond
        replica_xom.frt.http.mockresponse(primary_file_path, status_code=410)

        # and then we try to see if we can replicate the create and del changes
        caplog.clear()
        replay(xom, replica_xom)
        while 1:
            replica_xom.replica_thread.wait(error_queue=True)
            records = caplog.getrecords("ignoring because of later deletion")
            if len(records):
                break

        (rec,) = records
        assert rec.args == (entry.relpath,)

        with replica_xom.keyfs.read_transaction():
            r_entry = replica_xom.filestore.get_file_entry(entry.relpath)
            assert not r_entry.file_exists()

    @pytest.mark.slow
    @pytest.mark.mock_frt_http
    def test_fetch_pypi_nomd5(self, gen, xom, replica_xom):
        replay(xom, replica_xom)
        content1 = b'hello'
        link = gen.pypi_package_link("some-1.8.zip", hash_spec=False)
        with xom.keyfs.write_transaction():
            entry = xom.filestore.maplink(link, "root", "pypi", "some")
            assert not entry.file_exists()
            assert entry.best_available_hash_spec is None
            assert not entry.hashes

        replay(xom, replica_xom)
        with replica_xom.keyfs.read_transaction():
            r_entry = replica_xom.filestore.get_file_entry(entry.relpath)
            assert not r_entry.file_exists()
            assert r_entry.meta
            assert r_entry.best_available_hash_spec is None
            assert not r_entry.hashes

        with xom.keyfs.write_transaction():
            entry.file_set_content(content1, hashes=get_hashes(content1))

        primary_url = replica_xom.config.primary_url
        primary_file_path = primary_url.joinpath(entry.relpath).url
        # simulate some 500 primary server error
        replica_xom.frt.http.mockresponse(primary_file_path, code=500, content=b"")
        with pytest.raises(MissingFileException) as e:
            # the event handling will stop with an exception
            replay(xom, replica_xom)
        assert str(e.value) == "missing file 'root/pypi/+e/https_pypi.org_package_some/some-1.8.zip' at serial 2"
        assert replica_xom.keyfs.get_current_serial() == xom.keyfs.get_current_serial()
        # event handling hasn't progressed
        assert replica_xom.keyfs.notifier.read_event_serial() == 1
        # we also got an error entry
        replication_errors = replica_xom.replica_thread.shared_data.errors
        assert list(replication_errors.errors.keys()) == [
            'root/pypi/+e/https_pypi.org_package_some/some-1.8.zip']

        # now get the real thing
        replica_xom.frt.http.mockresponse(primary_file_path, content=content1)
        # wait for the error queue to clear
        replica_xom.replica_thread.wait(error_queue=True)
        # there should be no errors anymore
        assert replication_errors.errors == {}
        # and the file should exist
        with replica_xom.keyfs.read_transaction():
            assert r_entry.file_exists()
            assert r_entry.file_get_content() == content1
        # and the event handling should continue
        replay(xom, replica_xom)
        # event handling has continued
        assert replica_xom.keyfs.notifier.read_event_serial() == replica_xom.keyfs.get_current_serial()

    def test_cache_remote_file_fails(self, xom, replica_xom, gen,
                                     pypistage, monkeypatch):
        from devpi_server.filestore import BadGateway
        l = []
        monkeypatch.setattr(xom.keyfs, "wait_tx_serial",
                            lambda x: l.append(x))
        with xom.keyfs.write_transaction():
            link = gen.pypi_package_link("pytest-1.8.zip")
            entry = xom.filestore.maplink(link, "root", "pypi", "pytest")
            assert entry.best_available_hash_value is not None
            assert entry.hashes
            assert not entry.file_exists()
        replay(xom, replica_xom)
        with replica_xom.keyfs.read_transaction():
            entry = replica_xom.filestore.get_file_entry(entry.relpath)
            url = replica_xom.config.primary_url.joinpath(entry.relpath).url
            pypistage.xom.http.mockresponse(url, status_code=500)
            stage = replica_xom.model.getstage('root/pypi')
            with pytest.raises(BadGateway) as e:
                list(iter_remote_file_replica(stage, entry, entry.url))
            e.match('received 500 from primary')
            e.match('pypi.org/package/some/pytest-1.8.zip: received 404')

    def test_cache_remote_file_fetch_original(self, xom, replica_xom, gen,
                                              pypistage, monkeypatch):
        l = []
        monkeypatch.setattr(xom.keyfs, "wait_tx_serial",
                            lambda x: l.append(x))
        content = b"123"
        with xom.keyfs.write_transaction():
            md5_1 = get_hashes(content, hash_types=("md5",)).get_spec("md5")
            link = gen.pypi_package_link("pytest-1.8.zip", hash_spec=md5_1)
            entry = xom.filestore.maplink(link, "root", "pypi", "pytest")
            assert entry.best_available_hash_spec == md5_1
            assert not entry.file_exists()
        replay(xom, replica_xom)
        with replica_xom.keyfs.read_transaction():
            headers = {
                "content-length": "3",
                "last-modified": "Thu, 25 Nov 2010 20:00:27 GMT",
                "content-type": ("application/zip", None)}
            entry = replica_xom.filestore.get_file_entry(entry.relpath)
            url = replica_xom.config.primary_url.joinpath(entry.relpath).url
            pypistage.xom.http.mockresponse(url, status_code=500)
            pypistage.xom.http.mockresponse(entry.url, headers=headers, content=content)
            stage = replica_xom.model.getstage('root/pypi')
            result = iter_remote_file_replica(stage, entry, entry.url)
            headers = next(result)
            # there should be one get
            (call_log_entry,) = [
                x for x in pypistage.xom.http.call_log if x["url"] == url
            ]
            # and it should have an authorization header
            assert call_log_entry['extra_headers']['Authorization'].startswith('Bearer')
            # and UUID header
            assert call_log_entry['extra_headers'][H_REPLICA_UUID]
            assert headers['content-length'] == '3'
            assert b"".join(result) == content

    @pytest.mark.mock_frt_http
    def test_checksum_mismatch(
        self, file_digest, xom, replica_xom, maketestapp, makemapp
    ):
        # this test might seem to be doing the same as test_fetch above, but
        # test_fetch creates a new transaction for the same file, which doesn't
        # happen 'in real life'™
        app = maketestapp(xom)
        mapp = makemapp(app)
        api = mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        r_app = maketestapp(replica_xom)
        # first we try to return something wrong
        primary_url = replica_xom.config.primary_url
        (path,) = mapp.get_release_paths('hello')
        file_path_info = FilePathInfo(RelPath(path[1:]), file_digest(content1))
        primary_file_url = primary_url.joinpath(path).url
        replica_xom.frt.http.mockresponse(primary_file_url, content=b"13")
        replay(xom, replica_xom, events=False)
        replica_xom.replica_thread.wait()
        assert xom.keyfs.get_current_serial() == replica_xom.keyfs.get_current_serial()
        replication_errors = replica_xom.replica_thread.shared_data.errors
        (error_key,) = replication_errors.errors.keys()
        assert error_key.startswith(f"{api.stagename}/+f/")
        assert error_key.endswith('/hello-1.0.zip')
        # the primary and replica are in sync, so getting the file on the
        # replica needs to fetch it again
        headers = {"content-length": "8",
                   "last-modified": "Thu, 25 Nov 2010 20:00:27 GMT",
                   "content-type": "application/zip",
                   "X-DEVPI-SERIAL": str(xom.keyfs.get_current_serial())}
        replica_xom.http.mockresponse(
            primary_file_url, code=200, content=content1, headers=headers
        )
        with replica_xom.keyfs.read_transaction() as tx:
            assert not tx.io_file.exists(file_path_info)
        r = r_app.get(path)
        assert r.status_code == 200
        assert r.body == content1
        with replica_xom.keyfs.read_transaction() as tx:
            assert tx.io_file.exists(file_path_info)
        replication_errors = replica_xom.replica_thread.shared_data.errors
        assert list(replication_errors.errors.keys()) == []

    @pytest.mark.mock_frt_http
    def test_bad_response_handling(
        self, caplog, file_digest, xom, replica_xom, maketestapp, makemapp
    ):
        # this test might seem to be doing the same as test_fetch above, but
        # test_fetch creates a new transaction for the same file, which doesn't
        # happen 'in real life'™
        app = maketestapp(xom)
        mapp = makemapp(app)
        api = mapp.create_and_use()
        content1 = mapp.makepkg("hello-1.0.zip", b"content1", "hello", "1.0")
        mapp.upload_file_pypi("hello-1.0.zip", content1, "hello", "1.0")
        r_app = maketestapp(replica_xom)
        # first we try to return something wrong
        primary_url = replica_xom.config.primary_url
        (path,) = mapp.get_release_paths("hello")
        file_path_info = FilePathInfo(RelPath(path[1:]), file_digest(content1))
        primary_file_url = primary_url.joinpath(path).url
        caplog.clear()
        replica_xom.frt.http.mockresponse(primary_file_url, code=500, content=content1)
        replay(xom, replica_xom, events=False)
        replica_xom.replica_thread.wait()
        assert xom.keyfs.get_current_serial() == replica_xom.keyfs.get_current_serial()
        replication_errors = replica_xom.replica_thread.shared_data.errors
        (error_key,) = replication_errors.errors.keys()
        assert error_key.startswith(f"{api.stagename}/+f/")
        assert error_key.endswith("/hello-1.0.zip")
        (record,) = caplog.getrecords(
            r"devpi_server\.replica\.FileReplicationError: \(<mockresponse"
        )
        assert "Error during file replication" in record.message
        assert "DeprecationWarning" not in record.message
        # the primary and replica are in sync, so getting the file on the
        # replica needs to fetch it again
        headers = {
            "content-length": "8",
            "last-modified": "Thu, 25 Nov 2010 20:00:27 GMT",
            "content-type": "application/zip",
            "X-DEVPI-SERIAL": str(xom.keyfs.get_current_serial()),
        }
        replica_xom.http.mockresponse(
            primary_file_url, code=200, content=content1, headers=headers
        )
        with replica_xom.keyfs.read_transaction() as tx:
            assert not tx.io_file.exists(file_path_info)
        r = r_app.get(path)
        assert r.status_code == 200
        assert r.body == content1
        with replica_xom.keyfs.read_transaction() as tx:
            assert tx.io_file.exists(file_path_info)
        replication_errors = replica_xom.replica_thread.shared_data.errors
        assert list(replication_errors.errors.keys()) == []


def test_get_simplelinks_perstage(monkeypatch, pypistage, replica_pypistage,
                                  pypiurls, replica_xom, xom):
    replica_xom.thread_pool.start_one(
        replica_xom.replica_thread.file_replication_threads[0])

    orig_simple = pypiurls.simple

    # prepare the data on primary
    pypistage.mock_simple("pytest", pkgver="pytest-1.0.zip")
    with xom.keyfs.write_transaction():
        pypistage.get_releaselinks("pytest")

    # replicate the state
    replay(xom, replica_xom)
    replica_pypistage.xom.http.call_log.clear()

    # now check
    pypiurls.simple = 'http://localhost:3111/root/pypi/+simple/'
    serial = xom.keyfs.get_current_serial()
    replica_pypistage.mock_simple(
        'pytest',
        text='<a href="https://pypi.org/pytest/pytest-1.0.zip">pytest-1.0.zip</a>',
        headers={'X-DEVPI-SERIAL': str(serial)})
    with replica_xom.keyfs.read_transaction():
        ret = replica_pypistage.get_releaselinks("pytest")
    assert len(ret) == 1
    assert ret[0].relpath == 'root/pypi/+e/https_pypi.org_pytest/pytest-1.0.zip'
    # there should be one get
    (call_log_entry,) = [
        x
        for x in replica_pypistage.xom.http.call_log
        if x["url"].startswith(pypiurls.simple)
    ]
    # and it should have an authorization header
    assert call_log_entry['extra_headers']['Authorization'].startswith('Bearer')
    # and UUID header
    assert call_log_entry['extra_headers'][H_REPLICA_UUID]

    # now we change the links and expire the cache
    pypiurls.simple = orig_simple
    pypistage.mock_simple("pytest", pkgver="pytest-1.1.zip", pypiserial=10001)
    pypistage.cache_retrieve_times.expire('pytest')
    with xom.keyfs.write_transaction():
        pypistage.get_releaselinks("pytest")
    assert xom.keyfs.get_current_serial() > serial

    # we patch wait_tx_serial so we can check it
    called = []

    def wait_tx_serial(serial, timeout=None):
        threadlog.info("Patched wait_tx_serial %s", serial)
        called.append(serial)
        assert xom.keyfs.get_current_serial() == serial
        assert replica_xom.keyfs.get_current_serial() < serial
        # save _import_subscriber
        import_subscriber = replica_xom.keyfs._import_subscriber
        # set _import_subscriber to empty dict, so no transaction is opened
        # during import_changes
        replica_xom.keyfs._import_subscriber = {}
        replay(xom, replica_xom, events=False)
        # restore _import_subscriber
        replica_xom.keyfs._import_subscriber = import_subscriber
        replica_xom.keyfs.restart_read_transaction()
        assert replica_xom.keyfs.get_current_serial() == serial
        return True

    monkeypatch.setattr(replica_xom.keyfs, 'wait_tx_serial', wait_tx_serial)
    pypiurls.simple = 'http://localhost:3111/root/pypi/+simple/'
    pypistage.mock_simple(
        'pytest',
        text='<a href="https://pypi.org/pkg/pytest-1.1.zip">pytest-1.1.zip</a>',
        pypiserial=10001,
        headers={'X-DEVPI-SERIAL': str(xom.keyfs.get_current_serial())})
    with replica_xom.keyfs.read_transaction():
        # make the replica believe it hasn't updated for a longer time
        r_pypistage = replica_xom.model.getstage("root/pypi")
        r_pypistage.cache_retrieve_times.expire("pytest")
        ret = replica_pypistage.get_releaselinks("pytest")
    assert called == [2]
    replay(xom, replica_xom)
    assert len(ret) == 1
    assert ret[0].relpath == 'root/pypi/+e/https_pypi.org_pytest/pytest-1.1.zip'


def test_replicate_deleted_user(mapp, replica_xom):
    replica_xom.thread_pool.start_one(
        replica_xom.replica_thread.file_replication_threads[0])
    mapp.create_and_use("hello/dev")
    content = mapp.makepkg("hello-1.0.tar.gz", b"content", "hello", "1.0")
    mapp.upload_file_pypi("hello-1.0.tar.gz", content, "hello", "1.0")
    mapp.delete_user("hello")
    # replicate the state
    replay(mapp.xom, replica_xom)
    # create again
    mapp.create_and_use("hello/dev")
    # replicate the state again
    replay(mapp.xom, replica_xom)


def test_auth_status_primary_down(maketestapp, replica_xom, mock):
    from devpi_server.model import UpstreamError
    testapp = maketestapp(replica_xom)
    calls = []
    with mock.patch('devpi_server.replica.proxy_request_to_primary') as prtm:
        def proxy_request_to_primary(*args, **kwargs):
            calls.append((args, kwargs))
            raise UpstreamError("foo")
        prtm.side_effect = proxy_request_to_primary
        r = testapp.get('/+api')
    assert len(calls) == 0
    assert r.json['result']['authstatus'] == ['noauth', '', []]


def test_primary_url_auth(makexom):
    from devpi_server.main import Fatal

    with pytest.raises(Fatal, match="basic auth.* not supported"):
        makexom(opts=["--primary-url=http://foo:pass@localhost"])


def test_replica_user_auth_before_other_plugins(makexom):
    from devpi_server import replica
    from devpi_server.auth import Auth
    from devpi_server.config import hookimpl
    from pyramid.httpexceptions import HTTPForbidden

    class Plugin:
        @hookimpl
        def devpiserver_auth_request(self, request, userdict, username, password):  # noqa: ARG002
            raise RuntimeError("Shouldn't be called")

        @hookimpl
        def devpiserver_auth_user(self, userdict, username, password):  # noqa: ARG002
            raise RuntimeError("Shouldn't be called")

    plugin = Plugin()
    # register both plugins, so the above plugin would normally be called first
    with pytest.warns(DeprecationWarning, match='new devpiserver_auth_request hook instead'):
        xom = makexom(plugins=[replica, plugin])
    auth = Auth(xom, "qweqwe")
    with xom.keyfs.read_transaction():
        # because the replica auth has tryfirst our plugin shouldn't be called
        with pytest.raises(HTTPForbidden):
            auth._get_auth_status(replica.REPLICA_USER_NAME, '')


def test_pkg_read_permission(makemapp, maketestapp, makexom):
    from devpi_common.types import ensure_unicode
    from devpi_server.config import hookimpl
    from devpi_server.model import ACLList
    from webob.headers import ResponseHeaders
    import itsdangerous

    class Plugin:
        @hookimpl
        def devpiserver_indexconfig_defaults(self, index_type):  # noqa: ARG002
            return {"acl_pkg_read": ACLList(["root"])}

        @hookimpl
        def devpiserver_stage_get_principals_for_pkg_read(self, ixconfig):
            return ixconfig.get("acl_pkg_read", None)

    plugin = Plugin()
    xom = makexom(plugins=[plugin])
    xom.config.nodeinfo["role"] = "primary"
    testapp = maketestapp(xom)
    mapp = makemapp(testapp)
    auth_serializer = itsdangerous.TimedSerializer(mapp.xom.config.get_replica_secret())
    uuid = "111"
    api = mapp.create_and_use("someuser/dev")
    mapp.upload_file_pypi("hello-1.0.tar.gz", b"content", "hello", "1.0")
    (path,) = mapp.get_release_paths("hello")
    # replica should be able to access the release
    testapp.xget(
        200,
        "/+authcheck",
        headers=ResponseHeaders(
            {
                H_REPLICA_UUID: uuid,
                "X-Original-URI": path,
                "Authorization": f"Bearer {ensure_unicode(auth_serializer.dumps(uuid))}",
            }
        ),
    )
    testapp.xget(
        200,
        path,
        headers=ResponseHeaders(
            {
                H_REPLICA_UUID: uuid,
                "Authorization": f"Bearer {ensure_unicode(auth_serializer.dumps(uuid))}",
            }
        ),
    )
    # after project deletion the file is marked as gone
    mapp.delete_project("hello")
    testapp.xget(
        200,
        "/+authcheck",
        headers=ResponseHeaders(
            {
                H_REPLICA_UUID: uuid,
                "X-Original-URI": path,
                "Authorization": f"Bearer {ensure_unicode(auth_serializer.dumps(uuid))}",
            }
        ),
    )
    testapp.xget(
        410,
        path,
        headers=ResponseHeaders(
            {
                H_REPLICA_UUID: uuid,
                "Authorization": f"Bearer {ensure_unicode(auth_serializer.dumps(uuid))}",
            }
        ),
    )
    # after index deletion the file is still marked as gone
    mapp.delete_index(api.stagename)
    testapp.xget(
        200,
        "/+authcheck",
        headers=ResponseHeaders(
            {
                H_REPLICA_UUID: uuid,
                "X-Original-URI": path,
                "Authorization": f"Bearer {ensure_unicode(auth_serializer.dumps(uuid))}",
            }
        ),
    )
    testapp.xget(
        410,
        path,
        headers=ResponseHeaders(
            {
                H_REPLICA_UUID: uuid,
                "Authorization": f"Bearer {ensure_unicode(auth_serializer.dumps(uuid))}",
            }
        ),
    )
    # also after user deletion
    mapp.delete_user(api.user)
    testapp.xget(
        200,
        "/+authcheck",
        headers=ResponseHeaders(
            {
                H_REPLICA_UUID: uuid,
                "X-Original-URI": path,
                "Authorization": f"Bearer {ensure_unicode(auth_serializer.dumps(uuid))}",
            }
        ),
    )
    testapp.xget(
        410,
        path,
        headers=ResponseHeaders(
            {
                H_REPLICA_UUID: uuid,
                "Authorization": f"Bearer {ensure_unicode(auth_serializer.dumps(uuid))}",
            }
        ),
    )


class TestFileReplicationSharedData:
    @pytest.fixture
    def shared_data(self, replica_xom):
        from devpi_server.replica import FileReplicationSharedData
        # allow on_import to run right away, so we don't need to rely
        # on the initial import thread for tests
        replica_xom.replica_thread.replica_metadata_in_sync_at = 0
        shared_data = FileReplicationSharedData(replica_xom)
        # No waiting on empty queues
        shared_data.QUEUE_TIMEOUT = 0.1
        return shared_data

    def test_mirror_priority(self, shared_data):
        from itertools import permutations
        result = []

        mirror_file = 'root/pypi/+f/3f8/3058ac9076112/pytest-2.0.0.zip'
        stage_file = 'root/dev/+f/274/e88b0b3d028fe/pytest-2.1.0.zip'
        deleted_file = 'root/dev1/+f/274/e88b0b3d028fe/pytest-2.2.0.zip'
        # set the index_types cache to prevent db access
        shared_data.set_index_type_for('root/pypi', 'mirror')
        shared_data.set_index_type_for('root/dev', 'stage')
        shared_data.set_index_type_for('root/dev1', None)

        def handler(index_type, serial, key, keyname, value, back_serial):
            result.append(key)
        # Regardless of the serial or add order, the stage should come first
        cases: list = []
        cases.extend(permutations(((mirror_file, 0), (stage_file, 0), (deleted_file, 0))))
        cases.extend(permutations(((mirror_file, 1), (stage_file, 0), (deleted_file, 0))))
        cases.extend(permutations(((mirror_file, 0), (stage_file, 1), (deleted_file, 0))))
        cases.extend(permutations(((mirror_file, 0), (stage_file, 0), (deleted_file, 1))))
        cases.extend(permutations(((mirror_file, 0), (stage_file, 1), (deleted_file, 2))))
        cases.extend(permutations(((mirror_file, 0), (stage_file, 2), (deleted_file, 1))))
        cases.extend(permutations(((mirror_file, 1), (stage_file, 0), (deleted_file, 2))))
        cases.extend(permutations(((mirror_file, 1), (stage_file, 2), (deleted_file, 0))))
        cases.extend(permutations(((mirror_file, 2), (stage_file, 0), (deleted_file, 1))))
        cases.extend(permutations(((mirror_file, 2), (stage_file, 1), (deleted_file, 0))))
        for (relpath1, serial1), (relpath2, serial2), (relpath3, serial3) in cases:
            key1 = shared_data.xom.keyfs.get_key_instance('STAGEFILE', relpath1)
            key2 = shared_data.xom.keyfs.get_key_instance('STAGEFILE', relpath2)
            key3 = shared_data.xom.keyfs.get_key_instance('STAGEFILE', relpath3)
            shared_data.on_import_file(None, serial1, key1, None, -1)
            shared_data.on_import_file(None, serial2, key2, None, -1)
            shared_data.on_import_file(None, serial3, key3, None, -1)
            assert shared_data.queue.qsize() == 3
            shared_data.process_next(handler)
            shared_data.process_next(handler)
            shared_data.process_next(handler)
            assert shared_data.queue.qsize() == 0
            assert result == [stage_file, mirror_file, deleted_file]
            result.clear()

    def test_serial_priority(self, shared_data):
        relpath = 'root/dev/+f/274/e88b0b3d028fe/pytest-2.1.0.zip'
        key = shared_data.xom.keyfs.get_key_instance('STAGEFILE', relpath)
        # set the index_types cache to prevent db access
        shared_data.set_index_type_for('root/dev', 'stage')
        result = []

        def handler(index_type, serial, key, keyname, value, back_serial):
            result.append(serial)

        # Later serials come first
        shared_data.on_import_file(None, 1, key, None, -1)
        shared_data.on_import_file(None, 100, key, None, -1)
        shared_data.on_import_file(None, 10, key, None, -1)
        assert shared_data.queue.qsize() == 3
        shared_data.process_next(handler)
        shared_data.process_next(handler)
        shared_data.process_next(handler)
        assert shared_data.queue.qsize() == 0
        assert result == [100, 10, 1]

    @pytest.mark.slow
    def test_error_queued(self, shared_data):
        relpath = 'root/dev/+f/274/e88b0b3d028fe/pytest-2.1.0.zip'
        key = shared_data.xom.keyfs.get_key_instance('STAGEFILE', relpath)
        # set the index_types cache to prevent db access
        shared_data.set_index_type_for('root/dev', 'stage')

        next_ts_result = []
        handler_result = []
        orig_next_ts = shared_data.next_ts

        def next_ts(delay):
            next_ts_result.append(delay)
            return orig_next_ts(delay)
        shared_data.next_ts = next_ts

        def handler(index_type, serial, key, keyname, value, back_serial):
            handler_result.append(key)
            raise ValueError

        shared_data.on_import_file(None, 0, key, None, -1)
        assert shared_data.queue.qsize() == 1
        assert shared_data.error_queue.qsize() == 0
        assert next_ts_result == []
        assert handler_result == []
        # An exception puts the info into the error queue
        shared_data.process_next(handler)
        assert shared_data.queue.qsize() == 0
        assert shared_data.error_queue.qsize() == 1
        assert next_ts_result == [11]
        assert handler_result == [relpath]
        # Calling again doesn't change anything,
        # because there is a delay on errors
        shared_data.process_next(handler)
        assert shared_data.queue.qsize() == 0
        assert shared_data.error_queue.qsize() == 1
        assert next_ts_result == [11]
        assert handler_result == [relpath]
        # When removing the delay check, the handler is called again and the
        # info re-queued with a longer delay
        shared_data.is_in_future = lambda ts: False
        shared_data.process_next(handler)
        assert shared_data.queue.qsize() == 0
        assert shared_data.error_queue.qsize() == 1
        assert next_ts_result == [11, 11 * shared_data.ERROR_QUEUE_DELAY_MULTIPLIER]
        assert handler_result == [relpath, relpath]
        while 1:
            # The delay is increased until reaching a maximum
            shared_data.process_next(handler)
            delay = next_ts_result[-1]
            if delay >= shared_data.ERROR_QUEUE_MAX_DELAY:
                break
        # then it will stay there
        shared_data.process_next(handler)
        delay = next_ts_result[-1]
        assert delay == shared_data.ERROR_QUEUE_MAX_DELAY
        # The number of retries should be reasonable.
        # Needs adjustment in case the ERROR_QUEUE_DELAY_MULTIPLIER
        # or ERROR_QUEUE_MAX_DELAY is changed
        assert len(next_ts_result) == 17
        assert len(handler_result) == 17

    def test_deleted_index(self, monkeypatch, shared_data):
        from devpi_server.replica import IndexType
        relpath = "root/dev/+f/274/e88b0b3d028fe/pytest-2.1.0.zip"
        key = shared_data.xom.keyfs.get_key_instance("STAGEFILE", relpath)

        result = []

        def handler(index_type, serial, key, keyname, value, back_serial):
            result.append((index_type, serial, key, keyname, value, back_serial))

        # simulate deleted index
        l = []

        class RootModel:
            def getstage(self, user, index=None):
                l.append((user, index))

        class Transaction:
            model = None

            def get_model(self, xom):  # noqa: ARG002
                if self.model is None:
                    self.model = RootModel()
                return self.model

        monkeypatch.setattr(
            shared_data.xom.keyfs._threadlocal,
            "tx", Transaction(), raising=False)

        shared_data.on_import_file(None, 1, key, None, -1)
        # it should still be queued to check primary and get a 410 for sure
        assert shared_data.queue.qsize() == 1
        shared_data.process_next(handler)
        ((index_type, serial, key, keyname, value, back_serial),) = result
        assert index_type == IndexType(None)
        assert key == relpath

    def test_recreated_index(self, monkeypatch, shared_data):
        from devpi_server.replica import IndexType
        relpath = "root/dev/+f/274/e88b0b3d028fe/pytest-2.1.0.zip"
        key = shared_data.xom.keyfs.get_key_instance("STAGEFILE", relpath)
        userkey = shared_data.xom.keyfs.get_key_instance("USER", "root/.config")

        result = []

        def handler(index_type, serial, key, keyname, value, back_serial):
            result.append(index_type)

        changes: dict[int, dict] = {
            0: {userkey: ({"indexes": {"dev": {"type": "stage"}}}, -1)},
            1: {key: (None, -1)},
            2: {userkey: ({}, 0)},
            3: {key: (None, -1)},
            4: {userkey: ({"indexes": {"dev": {"type": "mirror"}}}, 2)},
            5: {key: (None, -1)},
            6: {userkey: (None, 4)},
            7: {key: (None, -1)},
        }

        class Tx:
            def get_value_at(self, key, serial):
                return changes[serial][key][0]

        monkeypatch.setattr("devpi_server.keyfs.KeyFS.tx", Tx())

        # simulate index creation
        shared_data.on_import(0, changes[0])
        # import the file
        shared_data.on_import(1, changes[1])
        assert shared_data.queue.qsize() == 1
        shared_data.process_next(handler)
        (index_type,) = result
        assert index_type == IndexType("stage")
        result.clear()
        # simulate index deletion
        shared_data.on_import(2, changes[2])
        # import the file
        shared_data.on_import(3, changes[3])
        assert shared_data.queue.qsize() == 1
        shared_data.process_next(handler)
        (index_type,) = result
        assert index_type == IndexType(None)
        result.clear()
        # simulate index recreation
        shared_data.on_import(4, changes[4])
        # import the file
        shared_data.on_import(5, changes[5])
        assert shared_data.queue.qsize() == 1
        shared_data.process_next(handler)
        (index_type,) = result
        assert index_type == IndexType("mirror")
        result.clear()
        # simulate user deletion
        shared_data.on_import(6, changes[6])
        # import the file
        shared_data.on_import(7, changes[7])
        assert shared_data.queue.qsize() == 1
        shared_data.process_next(handler)
        (index_type,) = result
        assert index_type == IndexType(None)
