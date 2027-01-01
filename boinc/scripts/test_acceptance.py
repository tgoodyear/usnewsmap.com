"""Offline acceptance lifecycle tests; no Azure, SSH, keys, or paid resources."""
import argparse
import base64
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import select
import signal
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def module(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


A = module('acceptance')
S = module('acceptance_server')
C = module('acceptance_client')
RELEASE = dict(app='usnm_qwen', version_num=100, platform='x86_64-pc-linux-gnu', plan_class='docker_mt_2b')
PROFILE = dict(cpus=4, memory_bytes=6 * 1024**3, disk_bytes=40 * 1024**3, gpu='none', client_version=80213)
URL = 'https://boinc.usnewsmap.com/'
PROBE = dict(ready=True, project_url=URL, host_id=2, platform=RELEASE['platform'], cpus=4,
             memory_bytes=8 * 1024**3, disk_bytes=60 * 1024**3, gpus=[], client_version=80213,
             container_runtime=True)
CONFIG = dict(fixture='qwen-cpu', server_command=['server'],
              client=dict(mode='existing', dedicated_test_client=True, python_command=['python3', '-']))
DATA = b'{"transcription":"actual inference", "unit_error":null}'

class RegisteredVersionRouting(unittest.TestCase):
    def test_retry_rejects_an_inactive_or_doubled_version_before_inspecting_worker(self):
        def row(version, platform):
            return dict(version_num=version, platform=platform, plan_class="docker")
        for rows in ([], [row(28, "a")], [row(27, "a"), row(27, "a")]):
            db = MagicMock()
            with self.subTest(rows=rows), patch.object(S, "db_connect", return_value=db), \
                    patch.object(S, "query", return_value=rows), \
                    patch.object(S, "verify_version_files") as files:
                with self.assertRaisesRegex(ValueError, "unambiguous"):
                    S.verify_retry_worker(Path("/unused"), 27, "sha256:" + "a" * 64)
                files.assert_not_called()
            db.close.assert_called_once()

    def test_retry_binds_registered_signed_worker_not_tesseract_base(self):
        worker = "ghcr.io/tgoodyear/usnm-boinc-worker@sha256:" + "b" * 64
        image = "sha256:" + "b" * 64
        db = MagicMock()
        version = dict(id=1, version_num=27, xml_doc="signed", plan_class="docker", platform="x86_64-pc-linux-gnu")
        with patch.object(S, "db_connect", return_value=db), \
                patch.object(S, "query", return_value=[version]), \
                patch.object(S, "registered_version"), \
                patch.object(S, "verify_version_files", return_value=worker) as files, \
                patch.object(S.subprocess, "check_output") as inspect:
            S.verify_retry_worker(Path("/unused"), 27, image)
            for other in ["sha256:" + "a" * 64, "sha256:" + "c" * 64]:
                with self.assertRaisesRegex(ValueError, "worker digest differs"):
                    S.verify_retry_worker(Path("/unused"), 27, other)
            inspect.assert_not_called()
            files.assert_called_with(Path("/unused"), None, "signed")
        self.assertEqual(db.close.call_count, 3)

    def test_retry_accepts_one_version_with_a_row_per_platform(self):
        image = "sha256:" + "d" * 64
        worker = "ghcr.io/tgoodyear/usnm-boinc-worker@" + image
        rows = [dict(id=i, version_num=106, xml_doc=name, plan_class="docker", platform=name)
                for i, name in enumerate(["x86_64-pc-linux-gnu", "arm64-apple-darwin", "x86_64-apple-darwin"])]
        with patch.object(S, "db_connect", return_value=MagicMock()), \
                patch.object(S, "query", return_value=rows), \
                patch.object(S, "registered_version") as registered, \
                patch.object(S, "verify_version_files", return_value=worker):
            S.verify_retry_worker(Path("/unused"), 106, image)
            self.assertEqual(registered.call_count, 3)
            with self.assertRaisesRegex(ValueError, "worker digest differs"):
                S.verify_retry_worker(Path("/unused"), 106, "sha256:" + "e" * 64)

    def test_retry_refuses_another_plan_class_on_the_pinned_number(self):
        image = "sha256:" + "d" * 64
        worker = "ghcr.io/tgoodyear/usnm-boinc-worker@" + image
        rows = [dict(id=1, version_num=106, xml_doc="x", plan_class="docker", platform="p1"),
                dict(id=2, version_num=106, xml_doc="x", plan_class="docker_lines", platform="p1")]
        with patch.object(S, "db_connect", return_value=MagicMock()), \
                patch.object(S, "query", return_value=rows), \
                patch.object(S, "registered_version"), \
                patch.object(S, "verify_version_files", return_value=worker):
            with self.assertRaisesRegex(ValueError, "unambiguous"):
                S.verify_retry_worker(Path("/unused"), 106, image)

    def test_retry_checks_only_the_pinned_version_when_earlier_ones_stay_active(self):
        # A release keeps the earlier versions active, each with its own signed worker.
        image = "sha256:" + "d" * 64
        workers = {"old": "ghcr.io/tgoodyear/usnm-boinc-worker@sha256:" + "f" * 64,
                   "new": "ghcr.io/tgoodyear/usnm-boinc-worker@" + image}
        rows = [dict(id=1, version_num=106, xml_doc="old", plan_class="docker", platform="p1"),
                dict(id=2, version_num=114, xml_doc="new", plan_class="docker", platform="p1"),
                dict(id=3, version_num=114, xml_doc="new", plan_class="docker", platform="p2")]
        with patch.object(S, "db_connect", return_value=MagicMock()), \
                patch.object(S, "query", return_value=rows), \
                patch.object(S, "registered_version") as registered, \
                patch.object(S, "verify_version_files", side_effect=lambda project, _, xml: workers[xml]):
            S.verify_retry_worker(Path("/unused"), 114, image)
            self.assertEqual([call.args[1]["version_num"] for call in registered.call_args_list], [114, 114])
            with self.assertRaisesRegex(ValueError, "worker digest differs"):
                S.verify_retry_worker(Path("/unused"), 106, image)

    def test_retry_refuses_a_platform_row_with_another_digest(self):
        image = "sha256:" + "d" * 64
        workers = {"x": "ghcr.io/tgoodyear/usnm-boinc-worker@" + image,
                   "y": "ghcr.io/tgoodyear/usnm-boinc-worker@sha256:" + "f" * 64}
        rows = [dict(id=1, version_num=106, xml_doc="x", plan_class="docker", platform="p1"),
                dict(id=2, version_num=106, xml_doc="y", plan_class="docker", platform="p2")]
        with patch.object(S, "db_connect", return_value=MagicMock()), \
                patch.object(S, "query", return_value=rows), \
                patch.object(S, "registered_version"), \
                patch.object(S, "verify_version_files", side_effect=lambda project, _, xml: workers[xml]):
            with self.assertRaisesRegex(ValueError, "different signed workers"):
                S.verify_retry_worker(Path("/unused"), 106, image)

    def test_a_line_retry_needs_its_docker_lines_version(self):
        # #1621: a line job's worker is a docker_lines version; a page job's stays docker.
        worker = "ghcr.io/tgoodyear/usnm-boinc-worker@sha256:" + "b" * 64
        image = "sha256:" + "b" * 64
        lines = dict(id=1, version_num=108, xml_doc="signed", plan_class="docker_lines", platform="x86_64-pc-linux-gnu")
        with patch.object(S, "db_connect", return_value=MagicMock()), \
                patch.object(S, "query", return_value=[lines]), \
                patch.object(S, "registered_version") as registered, \
                patch.object(S, "verify_version_files", return_value=worker):
            S.verify_retry_worker(Path("/unused"), 108, image, "docker_lines")
            self.assertEqual(registered.call_args.args[1]["plan_class"], "docker_lines")
            with self.assertRaisesRegex(ValueError, "unambiguous"):
                S.verify_retry_worker(Path("/unused"), 108, image)
            with self.assertRaisesRegex(ValueError, "docker or docker_lines"):
                S.verify_retry_worker(Path("/unused"), 108, image, "docker_mt")

    def test_same_numeric_platform_versions_are_refused_but_distinct_versions_work(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE app(id INTEGER, name TEXT);
            CREATE TABLE platform(id INTEGER, name TEXT);
            CREATE TABLE app_version(id INTEGER, appid INTEGER, platformid INTEGER,
                                     version_num INTEGER, plan_class TEXT, deprecated INTEGER);
            INSERT INTO app VALUES(1,'usnm_qwen');
            INSERT INTO platform VALUES(1,'x86_64-pc-linux-gnu'),(2,'windows_x86_64');
            INSERT INTO app_version VALUES(50,1,1,107,'amd_vulkan_8b',0),
                                          (51,1,2,107,'amd_vulkan_8b',0);
        """)
        def sql_query(_db, sql, values):
            return [dict(row) for row in db.execute(sql.replace("%s", "?"), values)]
        linux = dict(app="usnm_qwen", version_num=107, platform="x86_64-pc-linux-gnu",
                     plan_class="amd_vulkan_8b")
        windows = dict(linux, platform="windows_x86_64")
        with patch.object(S, "query", side_effect=sql_query):
            for release in (linux, windows):
                with self.assertRaisesRegex(ValueError, "ambiguous app/version routing"):
                    S.registered_version(None, release)
            db.execute("UPDATE app_version SET version_num=108 WHERE id=51")
            self.assertEqual(S.registered_version(None, linux), 50)
            self.assertEqual(S.registered_version(None, dict(windows, version_num=108)), 51)


def evidence(run_id, **changes):
    output = dict(name='result.json', bytes=len(DATA), sha256=hashlib.sha256(DATA).hexdigest(),
                  base64=base64.b64encode(DATA).decode())
    return dict(run_id=run_id, release=RELEASE, state='validated', host_id=2, canonical_result_id=88,
                client_validate_state=1, client_outcome=1, client_server_state=5, outputs=[output], **changes)


class Workspace(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory(prefix='.acceptance-test-')
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name)
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        for sig, handler in handlers.items():
            self.addCleanup(signal.signal, sig, handler)


    def mock_az(self):
        stub, log = self.root / 'az', self.root / 'az-calls.jsonl'
        stub.write_text('#!' + sys.executable + '\n' + """import json,os,sys,time
args=sys.argv[1:]
with open(os.environ['AZ_CALLS'], 'a') as out: out.write(json.dumps(args)+'\\n')
if args[:2]==['account','show']: print(args[args.index('--subscription')+1])
elif args[:2]==['group','exists']: print('true')
elif args[:3]==['stack','group','show']: print(json.dumps({'keyVaultName':{'value':'test-vault'}}))
elif args[:3]==['deployment','group','create'] and os.environ.get('AZ_HANG'): time.sleep(10)
""")
        stub.chmod(0o700)
        return dict(PATH=str(self.root) + os.pathsep + os.environ['PATH'], AZ_CALLS=str(log))

    def runner(self, config=None, **bounds):
        args = argparse.Namespace(env='prod', timeout=5, command_timeout=1, cleanup_timeout=2,
                                  poll_interval=.001, evidence=self.root / 'evidence.json', **bounds)
        return A.Runner(args, copy.deepcopy(config or CONFIG), dict(RELEASE))


class Eligibility(Workspace):
    def test_runner_uses_configured_master_url_verbatim(self):
        self.assertEqual(self.runner().url, URL)

    def test_cpu_effective_resources_and_platform_fail_closed(self):
        A.eligible(PROBE, PROFILE, RELEASE, URL)
        for key, bad in [('cpus', 2), ('memory_bytes', 5 * 1024**3), ('disk_bytes', 2 * 1024**3),
                         ('platform', 'windows_x86_64'), ('host_id', 0), ('project_url', 'wrong'),
                         ('client_version', 80211), ('container_runtime', False)]:
            with self.subTest(key=key), self.assertRaises(A.AcceptanceError):
                A.eligible({**PROBE, key: bad}, PROFILE, RELEASE, URL)

    def test_gpu_cuda_compute_and_opencl_minima_are_enforced(self):
        release = {**RELEASE, 'plan_class': 'docker_nvidia_train'}
        profile = {**PROFILE, 'gpu': 'nvidia', 'cuda_version': 12080,
                   'compute_capability': 800, 'opencl_version': 300}
        caps = dict(cuda_version=12080, compute_capability=800, opencl_version=300)
        probe = {**PROBE, 'gpus': ['nvidia'], 'gpu_capabilities': {'nvidia': caps}}
        A.eligible(probe, profile, release, URL)
        for key in caps:
            with self.assertRaises(A.AcceptanceError):
                A.eligible({**probe, 'gpu_capabilities': {'nvidia': {**caps, key: caps[key] - 1}}},
                           profile, release, URL)

    def test_gpu_vendor_and_vram_and_native_do_not_require_docker(self):
        for plan, gpu, platform in [('nvidia_cuda_8b', 'nvidia', RELEASE['platform']),
                                    ('apple_gpu_8b', 'apple', 'arm64-apple-darwin'),
                                    ('intel_vulkan_8b', 'intel', 'windows_x86_64'),
                                    ('nvidia_vulkan_8b', 'nvidia', RELEASE['platform']),
                                    ('amd_vulkan_8b', 'amd', RELEASE['platform']),
                                    ('amd_vulkan_8b', 'amd', 'windows_x86_64')]:
            release = {**RELEASE, 'plan_class': plan, 'platform': platform}
            profile = {**PROFILE, 'gpu': gpu, 'gpu_memory_bytes': 7_000_000_000}
            probe = {**PROBE, 'platform': platform, 'gpus': [gpu],
                     'gpu_memory_bytes': {gpu: 8_000_000_000}, 'container_runtime': False}
            A.eligible(probe, profile, release, URL)
            for bad in ({'gpus': []}, {'gpus': ['intel' if gpu != 'intel' else 'amd']},
                        {'gpu_memory_bytes': {gpu: 1}}, {'platform': 'wrong'}):
                with self.assertRaises(A.AcceptanceError):
                    A.eligible({**probe, **bad}, profile, release, URL)

    def test_config_does_not_silently_choose_gpu_or_paid_client(self):
        path = self.root / 'config.json'
        path.write_text(json.dumps(CONFIG))
        _, release = A.load(path, 'usnm_qwen', '1.23', RELEASE['platform'], 'mt')
        self.assertEqual(release['version_num'], 123)
        for client in [dict(mode='existing', python_command=['python3']),
                       dict(mode='ephemeral', sku='Standard_NC4as_T4_v3')]:
            path.write_text(json.dumps({**CONFIG, 'client': client}))
            with self.assertRaises(A.AcceptanceError):
                A.load(path, 'usnm_qwen', '1.0', 'arm64-apple-darwin', 'apple_gpu_8b')


class Evidence(Workspace):
    def test_registration_upload_or_other_host_version_is_not_acceptance(self):
        self.assertIsNone(A.check_evidence(dict(run_id='x', release=RELEASE, state='pending'), RELEASE, 2, 'x'))
        for field, value in [('run_id', 'other'), ('release', {}), ('state', 'failed'), ('host_id', 3),
                             ('client_validate_state', 0), ('client_outcome', 3), ('client_server_state', 4),
                             ('canonical_result_id', 0), ('outputs', [])]:
            with self.subTest(field=field), self.assertRaises(A.AcceptanceError):
                status = evidence('x')
                status[field] = value
                A.check_evidence(status, RELEASE, 2, 'x')

    def test_hash_lengths_and_canonical_bytes_checked_without_logging_content(self):
        accepted = A.check_evidence(evidence('x'), RELEASE, 2, 'x')
        self.assertNotIn('actual inference', json.dumps(accepted))
        for key, value in [('sha256', '0' * 64), ('bytes', 0), ('base64', '')]:
            row = evidence('x')
            row['outputs'][0][key] = value
            with self.assertRaises(A.AcceptanceError):
                A.check_evidence(row, RELEASE, 2, 'x')


class Lifecycle(Workspace):
    def simulate(self, fail=None, ephemeral=False, statuses=None, busy=None):
        config = copy.deepcopy(CONFIG)
        if ephemeral:
            auth = self.root / 'authenticator'
            auth.write_text('a' * 32)
            auth.chmod(0o600)
            config['client'] = dict(mode='ephemeral', sku='Standard_D8s_v5', authenticator_file=str(auth))
        runner = self.runner(config)
        calls = []
        states = iter(statuses or [dict(state='pending', run_id=runner.run_id, release=RELEASE), evidence(runner.run_id)])
        group = {'exists': False}

        def call(argv, payload=None):
            calls.append((argv, payload))
            if argv == ['server']:
                request = json.loads(payload)
                action = request['action']
                if (busy or {}).get(action):
                    busy[action] -= 1
                    raise A.TransportBusy('busy')
                if fail == action:
                    raise A.AcceptanceError('injected ' + action)
                if action == 'reserve':
                    return json.dumps(dict(run_id=runner.run_id, release=RELEASE, profile=PROFILE, isolation_verified=fail != 'isolation'))
                if action == 'status':
                    return json.dumps(next(states))
                return json.dumps({'released': True, 'dispatched': True})
            if argv[0].endswith('boinc-test-client.sh'):
                group['exists'] = True
                if fail == 'create':
                    raise A.AcceptanceError('partial provisioning')
                return ''
            if argv[0] == 'az':
                self.assertIn('--subscription', argv)
                if argv[1:3] == ['group', 'exists']:
                    return str(group['exists']).lower()
                if argv[1:3] == ['group', 'delete']:
                    if fail == 'delete':
                        raise A.AcceptanceError('delete failed')
                    group['exists'] = False
                    return ''
                if argv[1:4] == ['vm', 'run-command', 'invoke']:
                    if fail == 'probe':
                        raise A.AcceptanceError('probe failed')
                    return '[stdout]\n' + json.dumps(PROBE) + '\n[stderr]'
            if argv == CONFIG['client']['python_command']:
                if fail == 'probe':
                    raise A.AcceptanceError('probe failed')
                return json.dumps(PROBE)
            raise AssertionError(argv)
        with patch.object(runner, 'call', side_effect=call):
            try:
                runner.execute()
            except A.AcceptanceError:
                pass
            finally:
                runner.finish()
        return runner, calls

    def test_existing_client_is_updated_never_deleted_or_detached(self):
        runner, calls = self.simulate()
        self.assertTrue(runner.report['accepted'])
        self.assertTrue(runner.report['cleanup_complete'])
        self.assertFalse(any('group' in argv or 'detach' in argv for argv, _ in calls))
        self.assertTrue(any("'update'" in (payload or '') for _, payload in calls))
        self.assertEqual(json.loads(calls[-1][1])['action'], 'release')

    def test_ephemeral_success_and_every_partial_failure_delete_unique_group(self):
        for failure in [None, 'create', 'probe', 'dispatch', 'status']:
            with self.subTest(failure=failure):
                runner, calls = self.simulate(failure, ephemeral=True)
                deletes = [argv for argv, _ in calls if argv[:3] == ['az', 'group', 'delete']]
                self.assertEqual(len(deletes), 1)
                self.assertIn(runner.group, deletes[0])
                self.assertIn(runner.run_id, runner.group)
                self.assertEqual(runner.report['accepted'], failure is None)
                self.assertTrue(runner.report['cleanup_complete'])

    def test_forced_provisioning_termination_removes_parent_owned_secret_params(self):
        auth = self.root / 'authenticator'
        auth.write_text('a' * 32)
        auth.chmod(0o600)
        runner = self.runner({**CONFIG, 'client': dict(mode='ephemeral', sku='Standard_D8s_v5',
                                                     authenticator_file=str(auth))})
        runner.args.command_timeout = 1.5
        reserve = dict(run_id=runner.run_id, release=RELEASE, profile=PROFILE, isolation_verified=True)
        with patch.dict(os.environ, {**self.mock_az(), 'AZ_HANG': '1'}), \
                patch.object(runner, 'az', return_value='false'), \
                patch.object(runner, 'server', side_effect=lambda action, **kw: reserve if action == 'reserve' else {'released': True}):
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    runner.execute()
                self.assertEqual(runner.provision_dir.stat().st_mode & 0o777, 0o700)
                params = runner.provision_dir / 'params.json'
                self.assertIn('a' * 32, params.read_text())
                self.assertEqual(params.stat().st_mode & 0o777, 0o600)
            finally:
                runner.finish()
        self.assertFalse(runner.provision_dir.exists())
        self.assertFalse(runner.auth_path.exists())
        self.assertTrue(runner.report['cleanup_complete'])

    def test_provisioning_workspace_removal_failure_cannot_claim_clean_acceptance(self):
        runner = self.runner()
        runner.provision_dir = self.root / 'private-provision'
        runner.provision_dir.mkdir(mode=0o700)
        runner.report['accepted'] = True
        with patch.object(A.shutil, 'rmtree', side_effect=OSError('injected')):
            self.assertFalse(runner.finish())
        self.assertFalse(runner.report['accepted'])
        self.assertIn('private provisioning workspace cleanup failed', runner.report['cleanup_errors'])

    def test_slow_azure_deletion_cannot_exhaust_fixture_release_budget(self):
        config = {**CONFIG, 'client': dict(mode='ephemeral', sku='Standard_D8s_v5')}
        runner = self.runner(config)
        runner.vm_owned = runner.reserved = True
        clock = [100.0]
        contacted = []
        def azure(argv):
            if argv[:2] == ['group', 'exists']:
                clock[0] += .8
                return 'true'
            return ''
        def server(action):
            self.assertGreater(runner.deadline - clock[0], 0)
            contacted.append(action)
            return {'released': True}
        with patch.object(A.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(A.time, 'sleep'), patch.object(runner, 'az', side_effect=azure), \
                patch.object(runner, 'server', side_effect=server):
            self.assertFalse(runner.finish())
        self.assertEqual(contacted, ['release'])
        self.assertFalse(runner.report['cleanup_complete'])

    def test_ephemeral_isolation_is_verified_before_attachment_and_keys_never_logged(self):
        runner, calls = self.simulate(ephemeral=True)
        reserve = json.loads(calls[0][1])
        self.assertEqual(reserve['authenticator_sha256'], hashlib.sha256(('a' * 32).encode()).hexdigest())
        create = next(argv for argv, _ in calls if argv[0].endswith('boinc-test-client.sh'))
        self.assertIn('--authenticator-file', create)
        self.assertFalse(runner.auth_path.exists())
        self.assertNotIn('a' * 32, json.dumps(runner.report))
        runner, calls = self.simulate('isolation', ephemeral=True)
        self.assertFalse(any(argv[0].endswith('boinc-test-client.sh') for argv, _ in calls))
        self.assertFalse(runner.auth_path.exists())

    def test_busy_server_transport_is_sent_again_for_every_action(self):
        busy = {'reserve': 2, 'dispatch': 1, 'status': 3, 'release': 1}
        runner, calls = self.simulate(busy=dict(busy))
        self.assertTrue(runner.report['accepted'])
        self.assertTrue(runner.report['cleanup_complete'])
        self.assertEqual(runner.report['server_busy_retries'], sum(busy.values()))
        actions = [json.loads(payload)['action'] for argv, payload in calls if argv == ['server']]
        self.assertEqual(actions, ['reserve'] * 3 + ['dispatch'] * 2 + ['status'] * 5 + ['release'] * 2)
        reserves = {payload for argv, payload in calls
                    if argv == ['server'] and json.loads(payload)['action'] == 'reserve'}
        self.assertEqual(len(reserves), 1)

    def test_server_transport_busy_past_deadlines_fails_without_clean_release(self):
        runner = self.runner()
        runner.args.cleanup_timeout = .05
        runner.deadline = time.monotonic() + .05
        with patch.object(runner, 'call', side_effect=A.TransportBusy('busy')) as call:
            with self.assertRaisesRegex(A.AcceptanceError, 'deadline'):
                runner.execute()
            self.assertFalse(runner.finish())
        self.assertGreater(call.call_count, 2)
        self.assertFalse(runner.report['accepted'])
        self.assertEqual(runner.report['cleanup_errors'], ['fixture reservation release unconfirmed'])

    def test_uncertain_reservation_is_released_and_no_client_is_created(self):
        runner, calls = self.simulate('reserve', ephemeral=True)
        self.assertFalse(runner.report['accepted'])
        self.assertEqual([json.loads(payload)['action'] for _, payload in calls], ['reserve', 'release'])

    def test_cleanup_failures_never_report_success_and_leave_recovery_identity(self):
        for failure in ('delete', 'release'):
            runner, _ = self.simulate(failure, ephemeral=True)
            self.assertFalse(runner.report['accepted'])
            self.assertFalse(runner.report['cleanup_complete'])
            self.assertTrue(runner.report['cleanup_errors'])

    def test_deadlines_bound_pending_inference(self):
        runner = self.runner()
        runner.deadline = time.monotonic() - 1
        with self.assertRaises(A.AcceptanceError):
            runner.pause()
        with self.assertRaises(A.AcceptanceError):
            runner.call(['az'])

    def test_command_timeout_and_failure_never_echo_stderr_secrets(self):
        before = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            A.run([sys.executable, '-c', 'import time; time.sleep(10)'], .05)
        self.assertLess(time.monotonic() - before, 2)
        with self.assertRaises(A.AcceptanceError) as error:
            A.run([sys.executable, '-c', 'import sys; print("secret", file=sys.stderr); sys.exit(9)'], 1)
        self.assertNotIn('secret', str(error.exception))
        self.assertNotIsInstance(error.exception, A.TransportBusy)
        with self.assertRaises(A.TransportBusy) as error:
            A.run([sys.executable, '-c', 'import sys; print("secret", file=sys.stderr); sys.exit(75)'], 1)
        self.assertNotIn('secret', str(error.exception))

    def test_real_az_subprocess_is_mocked_and_scoped(self):
        stub = self.root / 'az'
        log = self.root / 'az-calls.json'
        stub.write_text('#!' + sys.executable + '\nimport sys,json,os\nopen(os.environ["CALLS"],"w").write(json.dumps(sys.argv[1:])); print("false")\n')
        stub.chmod(0o700)
        runner = self.runner()
        with patch.dict(os.environ, PATH=str(self.root), CALLS=str(log)):
            self.assertEqual(runner.az(['group', 'exists', '-n', runner.group]).strip(), 'false')
        calls = json.loads(log.read_text())
        self.assertEqual(calls[-3:], ['--subscription', runner.subscription, '--only-show-errors'])
        self.assertIn(runner.run_id, calls[3])

    def test_sigterm_runs_bounded_fixture_cleanup_and_preserves_private_evidence(self):
        server = self.root / 'server.py'
        log = self.root / 'calls.jsonl'
        server.write_text("""import json,sys
request=json.load(sys.stdin)
with open(sys.argv[1], 'a') as out: out.write(json.dumps(request)+'\\n')
action=request['action']
if action=='reserve': print(json.dumps(dict(run_id=request['run_id'],release=request['release'],profile=""" + repr(PROFILE) + """,isolation_verified=True)))
elif action=='status': print(json.dumps(dict(run_id=request['run_id'],release=request['release'],state='pending')))
else: print(json.dumps(dict(released=True,dispatched=True)))
""")
        client = self.root / 'client.py'
        client.write_text('import json,sys; sys.stdin.read(); print(' + repr(json.dumps(PROBE)) + ')')
        config = {**CONFIG, 'server_command': [sys.executable, str(server), str(log)],
                  'client': {**CONFIG['client'], 'python_command': [sys.executable, str(client)]}}
        cfg = self.root / 'config.json'
        cfg.write_text(json.dumps(config))
        receipt = self.root / 'signal-receipt.json'
        process = subprocess.Popen([sys.executable, str(HERE / 'acceptance.py'), '--env', 'prod',
                                    '--config', str(cfg), '--app', RELEASE['app'], '--version', '1.0',
                                    '--platform', RELEASE['platform'], '--plan-class', RELEASE['plan_class'],
                                    '--evidence', str(receipt), '--poll-interval', '.02'],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            # Both limits only end a hang: four commands start before the first status request.
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if log.exists() and 'status' in log.read_text():
                    break
                if process.poll() is not None:
                    self.fail(process.communicate())
                time.sleep(.02)
            else:
                self.fail('runner did not reach pending state')
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 1, stdout + stderr)
            result = json.loads(receipt.read_text())
            self.assertFalse(result['accepted'])
            self.assertTrue(result['cleanup_complete'])
            self.assertIn('signal', result['error'])
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(log.read_text().splitlines()[-1])['action'], 'release')
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    def test_a_signal_while_a_command_starts_is_the_reported_error(self):
        # The signal lands in communicate() before it has set itself up.
        real, calls = subprocess.Popen._communicate, []

        def communicate(process, *args):
            calls.append(process)
            if len(calls) == 1:
                raise A.AcceptanceError('interrupted by signal 15')
            return real(process, *args)

        with patch.object(subprocess.Popen, '_communicate', communicate), \
                self.assertRaisesRegex(A.AcceptanceError, 'interrupted by signal 15'):
            A.run([sys.executable, '-c', 'import time; time.sleep(60)'], 60)
        self.assertEqual(calls[0].wait(60), -signal.SIGKILL)
        self.assertTrue(all(stream.closed for stream in (calls[0].stdin, calls[0].stdout, calls[0].stderr)))

    def test_timeout_kills_descendants_even_after_group_leader_exits(self):
        # The descendant holds the FIFO open for writing: its end is the reader's end of file.
        fifo = self.root / 'descendant'
        os.mkfifo(fifo)
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        source = ('import subprocess,sys; subprocess.Popen([sys.executable, "-c", '
                  '"import time; time.sleep(300)"], stdin=open(sys.argv[1], "w"))')

        def communicate(process, *_args, **_kwargs):
            # The time runs out once the group leader has exited, still unreaped as in a real run.
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            self.assertEqual(select.select([reader], [], [], 0)[0], [], 'the descendant is not running')
            raise subprocess.TimeoutExpired(process.args, .1)

        with patch.object(subprocess.Popen, 'communicate', communicate), \
                self.assertRaises(subprocess.TimeoutExpired):
            A.run([sys.executable, '-c', source, str(fifo)], .1)
        self.assertEqual(select.select([reader], [], [], 60)[0], [reader], 'the descendant still runs')
        self.assertEqual(os.read(reader, 1), b'')

    def test_cli_dry_run_is_offline_and_leaves_no_evidence(self):
        config = self.root / 'config.json'
        config.write_text(json.dumps(CONFIG))
        receipt = self.root / 'receipt.json'
        result = subprocess.run([sys.executable, str(HERE / 'acceptance.py'), '--env', 'prod', '--config', str(config),
                                 '--app', 'usnm_qwen', '--version', '1.0', '--platform', RELEASE['platform'],
                                 '--plan-class', RELEASE['plan_class'], '--evidence', str(receipt), '--dry-run'],
                                capture_output=True, text=True, env={**os.environ, 'PATH': '/nonexistent'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)['dry_run'])
        self.assertFalse(receipt.exists())
        # The retired argument is now rejected like any unknown option.
        result = subprocess.run([sys.executable, str(HERE / 'acceptance.py'), '--env', 'prod', '--config', str(config),
                                 '--app', 'usnm_qwen', '--version', '1.0', '--platform', RELEASE['platform'],
                                 '--plan-class', RELEASE['plan_class'], '--evidence', str(receipt), '--dry-run',
                                 '--coordination-claim', 'retired'],
                                capture_output=True, text=True, env={**os.environ, 'PATH': '/nonexistent'})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('unrecognized arguments: --coordination-claim', result.stderr)
        self.assertFalse(receipt.exists())


class ReleaseIntegration(Workspace):
    def test_release_ready_is_gated_on_acceptance_exit_status(self):
        text = (ROOT / 'boinc/scripts/boinc-app-release.sh').read_text()
        tail = text.partition('echo "   $appver_image"\n')[2]
        scripts = self.root / 'boinc' / 'scripts'
        scripts.mkdir(parents=True)
        provision = scripts / 'provision-boinc.sh'
        provision.write_text('#!/bin/sh\nexit 0\n')
        provision.chmod(0o700)
        stub = self.root / 'python3'
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "$CALLS"\nexit "$ACCEPTANCE_RC"\n')
        stub.chmod(0o700)
        (self.root / 'build').mkdir()
        settings = self.root / 'settings.json'
        settings.write_text('{"images":{"appver":"old"}}')
        for code in ('0', '7'):
            env = {**os.environ, 'PATH': str(self.root) + os.pathsep + os.environ['PATH'],
                   'PREPARE_ONLY': 'false', 'ENV_NAME': 'prod', 'APP': 'usnm_qwen', 'VERSION': '1.0',
                   'PLATFORM': RELEASE['platform'], 'PLAN_CLASS': RELEASE['plan_class'],
                   'appver_image': 'example@sha256:abc', 'work': str(self.root / 'build'),
                   'BOINC_SETTINGS': str(settings), 'ACCEPTANCE_CONFIG': 'config.json',
                   'ACCEPTANCE_RC': code, 'CALLS': str(self.root / 'calls')}
            shell = 'set -euo pipefail; die() { echo "$*" >&2; exit 1; }; acceptance_args=(--config config.json);\n' + tail
            result = subprocess.run(['bash', '-c', shell], cwd=self.root, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0 if code == '0' else 1, result.stderr)
            self.assertEqual('release-ready:' in result.stdout, code == '0')
            self.assertNotIn('--coordination-claim', (self.root / 'calls').read_text())
            if code != '0':
                self.assertIn('NOT release-ready', result.stderr)

    def test_prepare_only_rejects_acceptance_before_any_signing_or_azure(self):
        result = subprocess.run([str(ROOT / 'boinc/scripts/boinc-app-release.sh'), '--env', 'prod', '--app', 'usnm_ocr',
                                 '--version', '1.0', '--signing-host', 'unused', '--prepare-only',
                                 '--acceptance-config', 'unused.json', '--acceptance-evidence', 'unused-receipt.json'],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('unpublished candidate', result.stderr)


class ProvisioningHelper(Workspace):
    def helper(self, *args):
        with patch.dict(os.environ, self.mock_az()):
            return subprocess.run([str(ROOT / 'boinc/scripts/boinc-test-client.sh'), '--env', 'prod',
                                   '--resource-suffix', 'b' * 32, *args], cwd=ROOT, capture_output=True, text=True)

    def test_recovery_deletion_does_not_require_authenticator(self):
        result = self.helper('--delete')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in (self.root / 'az-calls.jsonl').read_text().splitlines()]
        deletion = next(call for call in calls if call[:2] == ['group', 'delete'])
        self.assertIn('usnm-boinc-test-rg-prod-' + 'b' * 32, deletion)
        self.assertIn('--subscription', deletion)

    def test_caller_owned_workspace_is_private_empty_and_not_removed_by_child(self):
        auth = self.root / 'authenticator'
        auth.write_text('a' * 32)
        # The helper changes to the checkout and accepts only a workspace beneath it, so this one
        # directory lives in target/, which git ignores, and is removed whatever the outcome.
        (ROOT / 'target').mkdir(exist_ok=True)
        workspace = Path(tempfile.mkdtemp(prefix='acceptance-workspace-', dir=ROOT / 'target'))
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)
        args = ['--create', '--what-if', '--authenticator-file', str(auth), '--work-dir', str(workspace)]
        result = self.helper(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((workspace / 'params.json').exists())
        self.assertNotIn('a' * 32, result.stdout + result.stderr)
        for mode in (0o700, 0o755):
            if mode == 0o755:
                (workspace / 'params.json').unlink()
            workspace.chmod(mode)
            result = self.helper(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('caller-owned private directory', result.stderr)


class ClientProbe(Workspace):
    def setUp(self):
        super().setUp()
        # The probe reads the free space where the client lives; a fixed 100 GiB disk keeps these
        # tests from depending on the disk of the machine that runs them (PROFILE needs 40 GiB).
        disk = patch.object(C.shutil, 'disk_usage', return_value=MagicMock(total=100 * 1024**3, used=0, free=100 * 1024**3))
        disk.start()
        self.addCleanup(disk.stop)

    def test_runtime_accepts_bounded_monitor_reader_without_changing_fallback(self):
        podman = b'{"host":{"arch":"amd64"},"store":{"graphRoot":"/fixture"}}'
        with patch.object(C.platform, 'system', return_value='Linux'), \
                patch.object(C.shutil, 'which', side_effect=lambda name: '/fixture/' + name), \
                patch.object(C.subprocess, 'run') as legacy:
            reader = MagicMock(side_effect=[TimeoutError('source timeout'), podman])
            self.assertTrue(C.container_runtime(read_command=reader))
            self.assertEqual([call.args[0][0] for call in reader.call_args_list],
                             ['/fixture/docker', '/fixture/podman'])
            legacy.assert_not_called()

    def state(self, **changes):
        values = dict(hostid=2, platform=RELEASE['platform'], cpus=4)
        values.update(changes)
        (self.root / 'client_state.xml').write_text(f'''<client_state>
        <platform_name>{values['platform']}</platform_name><core_client_major_version>8</core_client_major_version>
        <core_client_minor_version>2</core_client_minor_version><core_client_release>13</core_client_release>
        <host_info><p_ncpus>{values['cpus']}</p_ncpus><m_nbytes>{16 * 1024**3}</m_nbytes></host_info>
        <project><master_url>{URL}</master_url><hostid>{values['hostid']}</hostid><authenticator>SECRET</authenticator></project>
        </client_state>''')

    def test_effective_cpu_and_ram_limits_not_physical_host_advertisement(self):
        self.state()
        (self.root / 'global_prefs_override.xml').write_text('''<global_preferences>
        <max_ncpus_pct>50</max_ncpus_pct><ram_max_used_busy_pct>25</ram_max_used_busy_pct>
        <ram_max_used_idle_pct>90</ram_max_used_idle_pct></global_preferences>''')
        with patch.object(C, 'container_runtime', return_value=False):
            probe = C.probe(self.root, URL)
        self.assertEqual(probe['cpus'], 2)
        self.assertEqual(probe['memory_bytes'], 4 * 1024**3)
        self.assertEqual(probe['client_version'], 80213)
        self.assertNotIn('SECRET', json.dumps(probe))

    def test_zero_cpu_percentage_means_all_processors(self):
        self.state()
        (self.root / 'global_prefs_override.xml').write_text('<global_preferences><max_ncpus_pct>0</max_ncpus_pct></global_preferences>')
        with patch.object(C, 'container_runtime', return_value=False):
            probe = C.probe(self.root, URL)
        self.assertEqual(probe['cpus'], 4)
        A.eligible(probe, PROFILE, {**RELEASE, 'plan_class': 'mt'}, URL)

    def test_optional_runtime_failures_preserve_native_clients_and_try_fallback(self):
        self.state()
        podman = json.dumps({'host': {'arch': 'amd64'}, 'store': {'graphRoot': '/test'}})
        for error in (subprocess.TimeoutExpired('docker', 15), FileNotFoundError(), PermissionError()):
            with self.subTest(error=type(error).__name__), patch.object(C.platform, 'system', return_value='Linux'), \
                    patch.object(C.shutil, 'which', side_effect=lambda name: '/test/' + name), \
                    patch.object(C.subprocess, 'run', side_effect=[error, subprocess.CompletedProcess([], 0, podman)]) as run:
                self.assertTrue(C.container_runtime())
                self.assertEqual(run.call_args_list[-1].args[0][0], '/test/podman')
            with patch.object(C.platform, 'system', return_value='Linux'), \
                    patch.object(C.shutil, 'which', return_value='/test/runtime'), \
                    patch.object(C.subprocess, 'run', side_effect=error):
                probe = C.probe(self.root, URL)
            self.assertFalse(probe['container_runtime'])
            A.eligible(probe, PROFILE, {**RELEASE, 'plan_class': 'mt'}, URL)

    def test_mac_runtime_probes_boinc_helper_context_and_validates_output(self):
        helper = '/Library/Application Support/BOINC Data/Run_Podman'
        podman = '/opt/podman/bin/podman'
        outputs = [('', False), ('error: unavailable', False), ('{}', False), ('[]', False),
                   ('{"host":{},"store":{}}', False),
                   ('{"host":{"arch":"arm64"},"store":{"graphRoot":"/Library/Application Support/BOINC podman"}}', True)]
        for output, expected in outputs:
            with self.subTest(output=output), patch.object(C.platform, 'system', return_value='Darwin'), \
                    patch.object(C.os, 'access', return_value=True), patch.object(C, 'mac_podman', return_value=podman), \
                    patch.object(C.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, output)) as run:
                self.assertEqual(C.container_runtime(), expected)
                self.assertEqual(run.call_args.args[0], [helper, podman, 'info', '--format=json'])

    def test_runtime_requires_structured_server_identity_not_only_exit_status(self):
        for output, code, expected in [('', 0, False), ('{}', 0, False), ('[]', 0, False),
                                      ('{"ServerVersion":""}', 0, False),
                                      ('{"ServerVersion":"27.0"}', 1, False),
                                      ('{"ServerVersion":"27.0"}', 0, True)]:
            with self.subTest(output=output, code=code), patch.object(C.platform, 'system', return_value='Linux'), \
                    patch.object(C.shutil, 'which', side_effect=lambda name: '/test/docker' if name == 'docker' else None), \
                    patch.object(C.subprocess, 'run', return_value=subprocess.CompletedProcess([], code, output)) as run:
                self.assertEqual(C.container_runtime(), expected)
                self.assertEqual(run.call_args.args[0], ['/test/docker', 'info', '--format', '{{json .}}'])
        for error in (OSError(), subprocess.TimeoutExpired('Run_Podman', 15)):
            with patch.object(C.platform, 'system', return_value='Darwin'), patch.object(C.os, 'access', return_value=True), \
                    patch.object(C, 'mac_podman', return_value='/opt/podman/bin/podman'), \
                    patch.object(C.subprocess, 'run', side_effect=error):
                self.assertFalse(C.container_runtime())

    def test_mac_discovery_uses_terminal_path_then_installer_and_homebrew(self):
        output = subprocess.CompletedProcess([], 0, 'PATH="/opt/local/bin:/usr/bin"; export PATH;')
        with patch.object(C.subprocess, 'run', return_value=output), \
                patch.object(C.shutil, 'which', return_value='/opt/local/bin/podman') as which:
            self.assertEqual(C.mac_podman(), '/opt/local/bin/podman')
            which.assert_called_once_with('podman', path='/opt/local/bin:/usr/bin')
        for arch, fallback in [('arm64', '/opt/homebrew/bin/podman'), ('x86_64', '/usr/local/bin/podman')]:
            with patch.object(C.subprocess, 'run', side_effect=OSError()), patch.object(C.shutil, 'which', return_value=None), \
                    patch.object(C.platform, 'machine', return_value=arch), \
                    patch.object(C.os, 'access', side_effect=lambda path, mode: path == fallback):
                self.assertEqual(C.mac_podman(), fallback)
        with patch.object(C.platform, 'system', return_value='Darwin'), \
                patch.object(C.os, 'access', return_value=False), patch.object(C.subprocess, 'run') as run:
            self.assertFalse(C.container_runtime())
            run.assert_not_called()

    def test_mac_boinccmd_uses_installed_app_when_path_is_restricted(self):
        with patch.object(C.platform, 'system', return_value='Darwin'), patch.object(C.shutil, 'which', return_value=None), \
                patch.object(C.os, 'access', return_value=True):
            self.assertEqual(C.boinccmd(), '/Applications/BOINCManager.app/Contents/Resources/boinccmd')

    def test_probe_reads_actual_gpu_capability_properties(self):
        self.state()
        state = C.ET.parse(self.root / 'client_state.xml')
        node = C.ET.SubElement(C.ET.SubElement(state.getroot(), 'coprocs'), 'coproc_cuda')
        for key, value in {'count': '1', 'cudaVersion': '12080', 'opencl_device_version': 'OpenCL 3.0 CUDA'}.items():
            C.ET.SubElement(node, key).text = value
        prop = C.ET.SubElement(node, 'prop')
        for key, value in {'major': '8', 'minor': '0', 'totalGlobalMem': str(16 * 1024**3)}.items():
            C.ET.SubElement(prop, key).text = value
        state.write(self.root / 'client_state.xml')
        with patch.object(C, 'container_runtime', return_value=False):
            probe = C.probe(self.root, URL)
        self.assertEqual(probe['gpu_capabilities']['nvidia'],
                         dict(cuda_version=12080, compute_capability=800, opencl_version=300))

    def test_probe_reports_boinc_ati_as_amd_for_native_vulkan(self):
        self.state()
        state = C.ET.parse(self.root / 'client_state.xml')
        node = C.ET.SubElement(C.ET.SubElement(state.getroot(), 'coprocs'), 'coproc_ati')
        for key, value in {'count': '1', 'available_ram': str(16 * 1024**3),
                           'opencl_device_version': 'OpenCL 3.0 AMD'}.items():
            C.ET.SubElement(node, key).text = value
        state.write(self.root / 'client_state.xml')
        with patch.object(C, 'container_runtime', return_value=False):
            probe = C.probe(self.root, URL)
        self.assertEqual(probe['gpus'], ['amd'])
        self.assertEqual(probe['gpu_memory_bytes']['amd'], 16 * 1024**3)
        self.assertEqual(probe['gpu_capabilities']['amd']['opencl_version'], 300)

    def test_disk_quota_subtracts_existing_usage_and_zero_absolute_is_unlimited(self):
        total, free, used = 100_000_000_000, 60_000_000_000, 20_000_000_000
        self.assertEqual(C.disk_allowance(total, free, used, {'disk_max_used_pct': 25,
                         'disk_max_used_gb': 50, 'disk_min_free_gb': 10}), 5_000_000_000)
        self.assertEqual(C.disk_allowance(total, free, used, {'disk_max_used_pct': 90,
                         'disk_max_used_gb': 25, 'disk_min_free_gb': 10}), 5_000_000_000)
        self.assertEqual(C.disk_allowance(total, free, used, {'disk_max_used_gb': 0}), 59_900_000_000)
        self.assertEqual(C.disk_allowance(total, free, used, {'disk_max_used_pct': 10}), 0)
        data = self.root / 'cached-model'
        data.write_bytes(b'fixture data')
        usage = C.directory_usage(self.root)
        self.assertGreaterEqual(usage, data.stat().st_size)
        (self.root / 'slot-link').symlink_to(data)
        self.assertEqual(C.directory_usage(self.root), usage)

    def test_real_boinccmd_update_argv_is_mocked_and_has_no_authenticator(self):
        stub = self.root / 'boinccmd'
        log = self.root / 'calls.json'
        stub.write_text('#!' + sys.executable + '\nimport os,json,sys\nopen(os.environ["CALLS"],"w").write(json.dumps(sys.argv[1:]))\n')
        stub.chmod(0o700)
        result = subprocess.run([sys.executable, str(HERE / 'acceptance_client.py'), '--action', 'update', '--project-url', URL],
                                capture_output=True, text=True,
                                env={**os.environ, 'PATH': str(self.root), 'BOINC_DIR': str(self.root), 'CALLS': str(log)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(log.read_text()), ['--project', URL, 'update'])
        self.assertEqual(result.stdout.strip(), '{}')


class Server(Workspace):
    def amd_manifest(self):
        return {**self.manifest(), 'release': {**RELEASE, 'plan_class': 'amd_vulkan_8b'},
                'batch': 8, 'profile': {**PROFILE, 'gpu': 'amd', 'disk_bytes': 19327352832,
                                       'memory_bytes': 6442450944}}

    def amd_unit(self, manifest):
        return dict(id=300, name=manifest['workunit_name'], app_name='usnm_qwen', app_version_num=100,
                    batch=8, canonical_resultid=0, error_mask=0,
                    transitioner_flags=2, transition_time=2147483647, need_validate=0,
                    result_template_file='templates/qwen_out',
                    xml_doc=b'<file_info><name>page.jpg</name></file_info>', **S.bounds(manifest))

    def test_amd_stage_audit_admit_reserve_dispatch_preserves_one_workunit(self):
        manifest = self.amd_manifest()
        release = manifest['release']
        path = self.root / 'fixture.json'
        path.write_text(json.dumps(manifest))
        tree = C.ET.parse(ROOT / 'boinc/project/plan_class_spec.xml')
        tree.write(self.root / 'plan_class_spec.xml')
        request = dict(action='stage', fixture='fixture', run_id='a' * 32, release=release)
        state = {'created': False}
        unit = self.amd_unit(manifest)
        results = []
        def query(db, sql, args):
            if 'FROM app_version' in sql:
                return [dict(id=7)]
            if 'FROM host' in sql:
                return [dict(id=args[0])]
            if 'FROM workunit w JOIN app' in sql:
                self.assertEqual(args, (300, manifest['workunit_name']))
                return [unit] if state['created'] else []
            if 'FROM workunit' in sql:
                return [dict(id=300)] if state['created'] else []
            if 'FROM result' in sql:
                return results
            if 'FROM assignment' in sql:
                return []
            raise AssertionError(sql)
        def create(argv, **kwargs):
            self.assertTrue(argv[0].endswith('/bin/create_work'))
            self.assertNotIn('--target_host', argv)
            self.assertIn('--no_new_results', argv)
            self.assertEqual(argv[argv.index('--app_version_num') + 1], '100')
            self.assertEqual(argv[argv.index('--delay_bound') + 1], '259200')
            state['created'] = True
        db = MagicMock()
        with patch.object(S, 'query', side_effect=query), patch.object(S, 'isolated_account'), \
                patch.object(S, 'template_check', return_value='approved'), patch.object(S, 'fixture_inputs'), \
                patch.object(S.subprocess, 'run', side_effect=create) as run:
            staged = S.handle(request, self.root, self.root, db)
            self.assertEqual(staged, dict(staged=True, audited_workunit_id=300, admission_changed=False))
            self.assertEqual(run.call_count, 1)
            # No re-stage/duplicate mutation, even with a different transport run.
            with self.assertRaisesRegex(ValueError, 'reconcile'):
                S.handle({**request, 'run_id': 'b' * 32}, self.root, self.root, db)
            manifest['audited_workunit_id'] = 300
            path.write_text(json.dumps(manifest))
            request['action'] = 'reserve'
            with self.assertRaisesRegex(ValueError, 'never auto-open'):
                S.handle(request, self.root, self.root, db)
            node = next(n for n in tree.getroot() if n.findtext('name') == 'amd_vulkan_8b')
            node.find('min_wu_id').text = node.find('max_wu_id').text = '300'
            tree.write(self.root / 'plan_class_spec.xml')
            reserved = S.handle(request, self.root, self.root, db)
            self.assertEqual(reserved['workunit'], manifest['workunit_name'])
            original_xml = unit['xml_doc']
            unit['xml_doc'] += b'\n'
            with self.assertRaisesRegex(ValueError, 'payload changed'):
                S.handle({**request, 'action': 'dispatch', 'host_id': 2}, self.root, self.root, db)
            unit['xml_doc'] = original_xml
            results.append(dict(id=1, server_state=2, sent_time=0, hostid=0, userid=0))
            with self.assertRaisesRegex(ValueError, 'no results'):
                S.handle({**request, 'action': 'dispatch', 'host_id': 2}, self.root, self.root, db)
            results.clear()
            # A close after reserve must prevent dispatch without creating or assigning anything.
            node.find('min_wu_id').text, node.find('max_wu_id').text = '2', '1'
            tree.write(self.root / 'plan_class_spec.xml')
            with self.assertRaisesRegex(ValueError, 'never auto-open'):
                S.handle({**request, 'action': 'dispatch', 'host_id': 2}, self.root, self.root, db)
            node.find('min_wu_id').text = node.find('max_wu_id').text = '300'
            tree.write(self.root / 'plan_class_spec.xml')
            self.assertTrue(S.handle({**request, 'action': 'dispatch', 'host_id': 2}, self.root, self.root, db)['dispatched'])
            self.assertEqual(run.call_count, 1, 'dispatch must not create a fresh out-of-bound unit')
            self.assertEqual([call.args[1] for call in db.cursor.return_value.execute.call_args_list],
                             [(2, 300), (3, 300)])
            with self.assertRaisesRegex(ValueError, 'duplicate dispatch'):
                S.handle({**request, 'action': 'dispatch', 'host_id': 2}, self.root, self.root, db)
            with patch.object(S, 'status', return_value={'state': 'validated'}) as status:
                self.assertEqual(S.handle({**request, 'action': 'status'}, self.root, self.root, db)['state'], 'validated')
                record = status.call_args.args[2]
                self.assertEqual(record['workunit'], manifest['workunit_name'])
                self.assertEqual(record['audited_workunit_id'], 300)
                self.assertEqual(record['app_version_id'], 7)
                self.assertEqual(record['host_id'], 2)

    def test_audited_amd_rejects_changed_science_payload_and_sent_results(self):
        manifest = {**self.amd_manifest(), 'audited_workunit_id': 300}
        unit = self.amd_unit(manifest)
        results = [dict(id=i, server_state=2, sent_time=0, hostid=0, userid=0) for i in (1, 2)]
        def check(wu=unit, replicas=None, assignments=None):
            with patch.object(S, 'query', side_effect=[[wu], replicas or [], assignments or []]):
                return S.audited_workunit(None, manifest)
        self.assertEqual(check()['id'], 300)
        for key, bad in [('batch', 18), ('canonical_resultid', 1), ('error_mask', 1),
                         ('app_name', 'usnm_surya'), ('app_version_num', 101),
                         ('min_quorum', 1), ('target_nresults', 1), ('rsc_disk_bound', 1),
                         ('transitioner_flags', 0), ('transition_time', 1), ('need_validate', 1),
                         ('result_template_file', 'templates/other'),
                         ('xml_doc', '<file_info><name>other</name></file_info>')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                check(wu={**unit, key: bad})
        for key, bad in [('server_state', 4), ('sent_time', 1), ('hostid', 2), ('userid', 42)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                check(replicas=[{**results[0], key: bad}, results[1]])
        with self.assertRaises(ValueError):
            check(replicas=results)
        with self.assertRaises(ValueError):
            check(assignments=[dict(id=1)])
        with patch.object(S, 'query', return_value=[]), self.assertRaises(ValueError):
            S.audited_workunit(None, manifest)

    @unittest.skipUnless(shutil.which('php'), 'PHP required for concurrent operator stop')
    def test_amd_dispatch_holds_policy_lock_until_commit_against_real_operator_stop(self):
        manifest = {**self.amd_manifest(), 'audited_workunit_id': 300}
        unit = self.amd_unit(manifest)
        (self.root / 'fixture.json').write_text(json.dumps(manifest))
        tree = C.ET.parse(ROOT / 'boinc/project/plan_class_spec.xml')
        node = next(n for n in tree.getroot() if n.findtext('name') == 'amd_vulkan_8b')
        node.find('min_wu_id').text = node.find('max_wu_id').text = '300'
        tree.write(self.root / 'plan_class_spec.xml')
        record = dict(run_id='a' * 32, release=manifest['release'], workunit=manifest['workunit_name'],
                      app_version_id=7, released=False, input_template_sha256='approved',
                      manifest_sha256=hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest(),
                      audited_workunit_id=300, workunit_xml_sha256=hashlib.sha256(unit['xml_doc']).hexdigest())
        journal = self.root / 'fixture.reservation.json'
        journal.write_text(json.dumps(record))
        request = dict(action='dispatch', fixture='fixture', run_id='a' * 32,
                       release=manifest['release'], host_id=2)
        stop = []
        def hashing(_project, _manifest):
            process = subprocess.Popen(
                ['php', '-r', 'require $argv[1]; echo "started\\n"; flush(); '
                 'native_qwen_cohort_write($argv[2], "amd_vulkan_8b", 0, true); echo "stopped\\n";',
                 str(HERE / 'native-qwen-cohort.php'), str(self.root)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            stop.append(process)
            self.assertEqual(process.stdout.readline(), 'started\n')
            with self.assertRaises(subprocess.TimeoutExpired):
                process.wait(timeout=.2)
        db = MagicMock()
        def commit():
            self.assertIsNone(stop[0].poll(), 'operator stop must remain blocked through assignment commit')
            self.assertEqual(S.scheduler_profile(self.root, manifest)['gpu'], 'amd')
        db.commit.side_effect = commit
        try:
            with patch.object(S, 'isolated_account'), patch.object(S, 'template_check', return_value='approved'), \
                    patch.object(S, 'fixture_inputs', side_effect=hashing), \
                    patch.object(S, 'audited_workunit', return_value=unit), \
                    patch.object(S, 'query', return_value=[{'id': 2}]):
                self.assertTrue(S.handle(request, self.root, self.root, db)['dispatched'])
            self.assertEqual([call.args[1] for call in db.cursor.return_value.execute.call_args_list],
                             [(2, 300), (3, 300)])
            stdout, stderr = stop[0].communicate(timeout=5)
            self.assertEqual(stop[0].returncode, 0, stderr)
            self.assertEqual(stdout, 'stopped\n')
            # When stop wins first, the same real policy refuses dispatch before hashing,
            # durable intent or assignment mutations.
            journal.write_text(json.dumps(record))
            db.reset_mock()
            with patch.object(S, 'isolated_account'), patch.object(S, 'template_check', return_value='approved'), \
                    patch.object(S, 'query', return_value=[{'id': 2}]), \
                    patch.object(S, 'fixture_inputs') as inputs, patch.object(S, 'durable') as durable, \
                    self.assertRaisesRegex(ValueError, 'never auto-open'):
                S.handle(request, self.root, self.root, db)
            inputs.assert_not_called()
            durable.assert_not_called()
            db.cursor.assert_not_called()
            db.commit.assert_not_called()
        finally:
            for process in stop:
                if process.poll() is None:
                    process.kill()
                process.communicate()

    def test_audited_status_queries_exact_reserved_id_not_only_name(self):
        manifest = {**self.amd_manifest(), 'audited_workunit_id': 300}
        record = dict(run_id='a' * 32, release=manifest['release'],
                      workunit=manifest['workunit_name'], audited_workunit_id=300)
        with patch.object(S, 'query', return_value=[]) as query:
            self.assertEqual(S.status(None, self.root, record, manifest)['state'], 'pending')
            self.assertIn('AND id=%s', query.call_args.args[1])
            self.assertEqual(query.call_args.args[2], (manifest['workunit_name'], 300))

    def test_amd_uncertain_stage_persists_intent_and_never_recreates(self):
        manifest = self.amd_manifest()
        (self.root / 'fixture.json').write_text(json.dumps(manifest))
        (self.root / 'plan_class_spec.xml').write_bytes((ROOT / 'boinc/project/plan_class_spec.xml').read_bytes())
        request = dict(action='stage', fixture='fixture', run_id='a' * 32, release=manifest['release'])
        with patch.object(S, 'isolated_account'), patch.object(S, 'template_check'), \
                patch.object(S, 'registered_version', return_value=7), patch.object(S, 'fixture_inputs'), \
                patch.object(S, 'query', return_value=[]), \
                patch.object(S.subprocess, 'run', side_effect=subprocess.TimeoutExpired('create_work', 60)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                S.handle(request, self.root, self.root, MagicMock())
            journal = json.loads((self.root / 'fixture.stage.json').read_text())
            self.assertTrue(journal['stage_intent'])
            with self.assertRaisesRegex(ValueError, 'reconcile'):
                S.handle({**request, 'run_id': 'b' * 32}, self.root, self.root, MagicMock())
            self.assertEqual(run.call_count, 1)

    def test_amd_fixture_and_scheduler_profile_remain_closed_until_operator_admission(self):
        release = {**RELEASE, 'plan_class': 'amd_vulkan_8b'}
        manifest = {**self.manifest(), 'release': release, 'batch': 8,
                    'audited_workunit_id': 300,
                    'profile': {**PROFILE, 'gpu': 'amd', 'disk_bytes': 19327352832, 'memory_bytes': 6442450944}}
        (self.root / 'fixture.json').write_text(json.dumps(manifest))
        self.assertEqual(S.fixture_load(self.root, 'fixture', release), manifest)
        source = ROOT / 'boinc/project/plan_class_spec.xml'
        tree = C.ET.parse(source)
        target = self.root / 'plan_class_spec.xml'
        tree.write(target)
        with self.assertRaisesRegex(ValueError, 'never auto-open cohorts'):
            S.scheduler_profile(self.root, manifest)
        node = next(n for n in tree.getroot() if n.findtext('name') == 'amd_vulkan_8b')
        node.find('min_wu_id').text = node.find('max_wu_id').text = '300'
        tree.write(target)
        profile = S.scheduler_profile(self.root, manifest)
        self.assertEqual(profile['gpu'], 'amd')
        self.assertEqual(profile['gpu_memory_bytes'], 7_000_000_000)
        self.assertEqual(profile['client_version'], max(80211, PROFILE['client_version']))
        with self.assertRaisesRegex(ValueError, 'GPU differs'):
            S.scheduler_profile(self.root, {**manifest, 'profile': {**PROFILE, 'gpu': 'intel'}})

    def setUp(self):
        super().setUp()
        (self.root / 'config.xml').write_text('<boinc><config><enable_assignment>1</enable_assignment></config></boinc>')

    def manifest(self):
        return dict(release=RELEASE, profile=PROFILE, batch=12, min_quorum=2,
                    workunit_name='usnm_qwen_' + 'a' * 64, peer_host_ids=[3], account_id=42,
                    input_template='qwen_in', output_template='qwen_out',
                    inputs=[dict(name='page.jpg', sha256='a' * 64)],
                    outputs=[dict(name='result.json', kind='json', equals={'unit_error': None}, nonempty=['transcription'])])

    def test_account_isolation_rejects_ordinary_work_and_wrong_credentials(self):
        manifest = self.manifest()
        user = dict(id=42, seti_id=1, teamid=0, authenticator='a' * 32)
        def rows(_db, sql, args):
            if 'FROM user' in sql:
                return [user]
            if 'FROM host' in sql:
                self.assertEqual(args[1], 42)
                return [{'id': args[0]}]
            return []
        with patch.object(S, 'query', side_effect=rows):
            S.isolated_account(None, manifest, host_id=2,
                               fingerprint=hashlib.sha256(('a' * 32).encode()).hexdigest())
            user['seti_id'] = 0
            with self.assertRaises(ValueError):
                S.isolated_account(None, manifest)
            user['seti_id'] = 1
            with self.assertRaises(ValueError):
                S.isolated_account(None, manifest, fingerprint='b' * 64)
        with patch.object(S, 'query', side_effect=lambda db, sql, args: [{'id': 99}] if 'FROM assignment' in sql else rows(db, sql, args)):
            with self.assertRaises(ValueError):
                S.isolated_account(None, manifest)

    def test_input_hashing_streams_bounded_chunks(self):
        sizes = []
        class Reader(io.BytesIO):
            def read(self, size=-1):
                sizes.append(size)
                return super().read(size)
        data = b'x' * (3 * 1024 * 1024 + 3)
        path = MagicMock()
        path.open.return_value = Reader(data)
        self.assertEqual(S.file_hash(path), hashlib.sha256(data).hexdigest())
        self.assertTrue(all(size == 1024 * 1024 for size in sizes))

    def test_template_and_effective_bounds_cannot_lower_manifest_quorum(self):
        manifest = self.manifest()
        templates = self.root / 'templates'
        templates.mkdir()
        path = templates / manifest['input_template']
        values = S.bounds(manifest)
        def write(values):
            path.write_text('<input_template><workunit>' + ''.join('<'+k+'>'+str(v)+'</'+k+'>' for k,v in values.items()) + '</workunit></input_template>')
        write(values)
        self.assertEqual(S.template_check(self.root, manifest), hashlib.sha256(path.read_bytes()).hexdigest())
        for key in ('min_quorum', 'target_nresults', 'rsc_memory_bound', 'rsc_disk_bound'):
            bad = {**values, key: values[key] + 1}
            write(bad)
            with self.assertRaises(ValueError):
                S.template_check(self.root, manifest)
            with self.assertRaises(ValueError):
                S.verify_bounds(bad, manifest)

    def test_canonical_result_cannot_bypass_requested_independent_quorum(self):
        manifest = {**self.manifest(), 'min_quorum': 3, 'peer_host_ids': [3, 4]}
        record = dict(run_id='a'*32, release=RELEASE, host_id=2, workunit=manifest['workunit_name'], app_version_id=7)
        wu = dict(id=1, canonical_resultid=88, error_mask=0, batch=12, assimilate_state=2, **S.bounds(manifest))
        client = dict(id=88, hostid=2, server_state=5, outcome=1, validate_state=1, app_version_id=7)
        with patch.object(S, 'query', side_effect=[[wu], [client, {**client, 'hostid': 3, 'id': 89}]]):
            self.assertEqual(S.status(None, self.root, record, manifest)['state'], 'pending')

    def test_connector_uses_shipped_verified_tls_options_and_rejects_plaintext(self):
        (self.root / 'config.xml').write_text('<boinc><config><db_host>test.invalid</db_host>'
             '<db_user>fixture</db_user><db_passwd>fixture-only</db_passwd><db_name>fixture</db_name></config></boinc>')
        driver = MagicMock()
        db = driver.connect.return_value
        db.cursor.return_value.fetchone.return_value = ('Ssl_cipher', 'TLS_AES_256_GCM_SHA384')
        with patch.dict(sys.modules, MySQLdb=driver), patch.object(S.Path, 'is_file', return_value=True):
            self.assertIs(S.db_connect(self.root), db)
            options = driver.connect.call_args.kwargs
            self.assertEqual(options['read_default_file'], '/usr/local/share/usnm/mysql-tls.cnf')
            self.assertEqual(options['read_default_group'], 'client')
            self.assertNotIn('ssl_mode', options)
            db.cursor.return_value.fetchone.return_value = ('Ssl_cipher', '')
            with self.assertRaises(ValueError):
                S.db_connect(self.root)
            db.close.assert_called_once()
        driver.connect.reset_mock()
        with patch.dict(sys.modules, MySQLdb=driver), patch.object(S.Path, 'is_file', return_value=False):
            with self.assertRaises(ValueError):
                S.db_connect(self.root)
        driver.connect.assert_not_called()

    def test_reservation_rejects_ambiguous_plan_or_platform_before_provisioning(self):
        manifest = self.manifest()
        request = dict(fixture='fixture', run_id='a' * 32, release=RELEASE, action='reserve')
        with patch.object(S, 'fixture_load', return_value=manifest), patch.object(S, 'isolated_account'), patch.object(S, 'template_check', return_value='approved'), \
                patch.object(S, 'scheduler_profile', return_value=PROFILE), \
                patch.object(S, 'query', side_effect=[[{'id': 7}], [{'id': 7}, {'id': 8}]]):
            with self.assertRaisesRegex(ValueError, 'ambiguous'):
                S.handle(request, self.root, self.root, MagicMock())
        self.assertFalse((self.root / 'fixture.reservation.json').exists())

    def test_fixture_requires_exact_quorum_peers_and_app_native_identity(self):
        path = self.root / 'fixture.json'
        manifest = self.manifest()
        path.write_text(json.dumps(manifest))
        self.assertEqual(S.fixture_load(self.root, 'fixture', RELEASE), manifest)
        for changes in ({'peer_host_ids': []}, {'peer_host_ids': [0]}, {'peer_host_ids': [3, 3]},
                        {'workunit_name': '../escape'}, {'release': {}}):
            path.write_text(json.dumps({**manifest, **changes}))
            with self.assertRaises(ValueError):
                S.fixture_load(self.root, 'fixture', RELEASE)

    def test_dispatch_keeps_exact_version_host_batch_and_independent_quorum(self):
        args = S.create_args(self.manifest(), 'acceptance_abc', 2)
        for key, value in [('--app_version_num', '100'), ('--target_host', '2'), ('--batch', '12'),
                           ('--min_quorum', '2'), ('--target_nresults', '2')]:
            self.assertEqual(args[args.index(key) + 1], value)

    def test_non_amd_audited_fixture_and_reservation_refuse_before_mutations(self):
        path = self.root / 'fixture.json'
        for plan in ('docker_mt_2b', 'mt', 'apple_gpu_8b', 'intel_vulkan_8b',
                     'nvidia_vulkan_8b', 'nvidia_cuda_8b', 'nvidia_cuda_2b'):
            release = {**RELEASE, 'plan_class': plan}
            manifest = {**self.manifest(), 'release': release, 'audited_workunit_id': 300}
            path.write_text(json.dumps(manifest))
            with self.subTest(plan=plan):
                for staging in (False, True):
                    with self.assertRaisesRegex(ValueError, 'AMD zero-result targeted staging'):
                        S.fixture_load(self.root, 'fixture', release, staging=staging)
                db = MagicMock()
                with patch.object(S, 'query') as query, patch.object(S, 'durable') as durable, \
                        patch.object(S.subprocess, 'run') as run, \
                        self.assertRaisesRegex(ValueError, 'AMD zero-result targeted staging'):
                    S.handle(dict(action='reserve', fixture='fixture', run_id='a' * 32, release=release),
                             self.root, self.root, db)
                query.assert_not_called()
                durable.assert_not_called()
                run.assert_not_called()
                self.assertEqual(db.mock_calls, [])
                self.assertFalse((self.root / 'fixture.reservation.json').exists())
                self.assertFalse((self.root / 'fixture.stage.json').exists())

    def test_output_contract_requires_real_inference_and_no_unit_error(self):
        rule = self.manifest()['outputs'][0]
        S.output_check(DATA, rule)
        for data in (b'', b'{}', b'{"transcription":"", "unit_error":null}',
                     b'{"transcription":"text", "unit_error":"failure"}'):
            with self.assertRaises((ValueError, KeyError)):
                S.output_check(data, rule)

    def test_scheduler_minima_never_lower_stricter_fixture_requirements(self):
        (self.root / 'plan_class_spec.xml').write_text('<plan_classes><plan_class><name>docker_mt_2b</name>'
            '<min_core_client_version>80213</min_core_client_version><gpu_type>none</gpu_type>'
            '<min_gpu_ram_mb>7000</min_gpu_ram_mb></plan_class></plan_classes>')
        manifest = self.manifest()
        manifest['profile'] = {**PROFILE, 'gpu_memory_bytes': 12 * 1024**3, 'client_version': 80400}
        profile = S.scheduler_profile(self.root, manifest)
        self.assertEqual(profile['gpu_memory_bytes'], 12 * 1024**3)
        self.assertEqual(profile['client_version'], 80400)

    def test_live_plan_batch_and_closed_cohort_guards(self):
        (self.root / 'plan_class_spec.xml').write_bytes((ROOT / 'boinc/project/plan_class_spec.xml').read_bytes())
        manifest = self.manifest()
        self.assertEqual(S.scheduler_profile(self.root, manifest)['client_version'], 80213)
        training = {**manifest, 'release': {**RELEASE, 'plan_class': 'docker_nvidia_train'},
                    'profile': {**PROFILE, 'gpu': 'nvidia'}}
        self.assertEqual(S.scheduler_profile(self.root, training)['cuda_version'], 12080)
        self.assertEqual(S.scheduler_profile(self.root, training)['compute_capability'], 800)
        manifest['batch'] = 0
        with self.assertRaises(ValueError):
            S.scheduler_profile(self.root, manifest)
        manifest['release'] = {**RELEASE, 'plan_class': 'nvidia_cuda_8b'}
        manifest['profile'] = {**PROFILE, 'gpu': 'nvidia'}
        manifest['batch'] = 8
        with self.assertRaises(ValueError):
            S.scheduler_profile(self.root, manifest)

    def test_dispatch_adds_only_exact_host_peer_assignments(self):
        manifest = self.manifest()
        (self.root / 'fixture.json').write_text(json.dumps(manifest))
        record = dict(run_id='a' * 32, release=RELEASE, workunit=manifest['workunit_name'],
                      app_version_id=7, released=False, input_template_sha256='approved',
                      manifest_sha256=hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest())
        (self.root / 'fixture.reservation.json').write_text(json.dumps(record))
        (self.root / 'config.xml').write_text('<boinc><config><enable_assignment>1</enable_assignment></config></boinc>')
        request = dict(action='dispatch', fixture='fixture', run_id='a' * 32, release=RELEASE, host_id=2)
        db = MagicMock()
        visibility = {'snapshot': False, 'created': False}
        def commit():
            visibility['snapshot'] = False
        def query(_db, sql, _args):
            if 'FROM host' in sql:
                visibility['snapshot'] = True
                return [{'id': 2}]
            return [{'id': 11, **S.bounds(manifest)}] if visibility['created'] and not visibility['snapshot'] else []
        def create(*_args, **_kwargs):
            self.assertFalse(visibility['snapshot'], 'host lookup transaction must end before external create_work')
            visibility['created'] = True
        db.commit.side_effect = commit
        with patch.object(S, 'isolated_account'), patch.object(S, 'template_check', return_value='approved'), \
                patch.object(S, 'query', side_effect=query), patch.object(S.subprocess, 'run', side_effect=create) as run:
            result = S.handle(request, self.root, self.root, db)
        run.assert_called_once()
        args = run.call_args.args[0]
        self.assertEqual(args[0], str(self.root / 'bin/create_work'))
        self.assertEqual(args[args.index('--target_host') + 1], '2')
        self.assertEqual(args[args.index('--target_nresults') + 1], '2')
        self.assertNotIn('--no_new_results', args)
        self.assertTrue(result['dispatched'])
        sql, values = db.cursor.return_value.execute.call_args.args
        self.assertIn('assignment', sql)
        self.assertIn('1, 0', sql)
        self.assertEqual(values, (3, 11))
        self.assertEqual(db.commit.call_count, 2)
        self.assertTrue(json.loads((self.root / 'fixture.reservation.json').read_text())['dispatched'])

    def test_release_of_another_runs_uncertain_reservation_is_non_destructive(self):
        journal = self.root / 'fixture.reservation.json'
        original = dict(run_id='a' * 32, released=False)
        journal.write_text(json.dumps(original))
        result = S.handle(dict(fixture='fixture', run_id='b' * 32, release=RELEASE, action='release'),
                          self.root, self.root, None)
        self.assertFalse(result['released'])
        self.assertEqual(json.loads(journal.read_text()), original)

    def test_reservation_collision_uncertain_dispatch_and_owned_release(self):
        manifest = self.manifest()
        manifest['inputs'][0]['sha256'] = hashlib.sha256(b'fixture').hexdigest()
        templates = self.root / 'templates'
        templates.mkdir()
        for name in ('qwen_in', 'qwen_out'):
            (templates / name).write_text('<template/>')
        (self.root / 'download').mkdir()
        page = self.root / 'download/page.jpg'
        page.write_bytes(b'fixture')
        (self.root / 'config.xml').write_text('<boinc><config><enable_assignment>1</enable_assignment></config></boinc>')
        request = dict(fixture='fixture', run_id='a' * 32, release=RELEASE, action='reserve')
        with patch.object(S, 'fixture_load', return_value=manifest), patch.object(S, 'isolated_account'), patch.object(S, 'template_check', return_value='approved'), patch.object(S, 'scheduler_profile', return_value=PROFILE), \
                patch.object(S, 'query', side_effect=lambda db, sql, args: [] if 'FROM workunit' in sql else [{'id': 7}]), patch.object(S.subprocess, 'run') as run:
            run.return_value.stdout = str(page)
            self.assertEqual(S.handle(request, self.root, self.root, None)['profile'], PROFILE)
            with self.assertRaises(ValueError):
                S.handle(request, self.root, self.root, None)
            run.side_effect = subprocess.TimeoutExpired('create_work', 60)
            request.update(action='dispatch', host_id=2)
            with self.assertRaises(subprocess.TimeoutExpired):
                S.handle(request, self.root, self.root, MagicMock())
            journal = self.root / 'fixture.reservation.json'
            self.assertTrue(json.loads(journal.read_text())['dispatch_intent'])
            with self.assertRaises(ValueError):
                S.handle(request, self.root, self.root, None)
            request['action'] = 'release'
            self.assertTrue(S.handle(request, self.root, self.root, None)['released'])
            self.assertTrue(json.loads(journal.read_text())['released'])

    def test_file_path_escape_is_rejected(self):
        outside = ROOT / 'README.md'
        with self.assertRaises(ValueError):
            S.below(self.root, str(outside))

    def test_validated_canonical_requires_success_from_the_requested_client_version(self):
        record = dict(run_id='a' * 32, release=RELEASE, host_id=2, workunit='acceptance_x', app_version_id=7)
        client = dict(id=88, hostid=2, server_state=5, outcome=1, validate_state=1, app_version_id=7)
        canonical = dict(client, xml_doc_in='<file_ref><file_name>output.json</file_name><open_name>result.json</open_name></file_ref>')
        upload = self.root / 'upload'
        upload.mkdir()
        output = upload / 'output.json'
        output.write_bytes(DATA)
        rows = [[dict(id=1, canonical_resultid=88, error_mask=0, batch=12, assimilate_state=0, **S.bounds(self.manifest()))], [client, {**client, 'hostid': 3, 'id': 89}], [canonical]]
        with patch.object(S, 'query', side_effect=rows), patch.object(S.subprocess, 'run') as run:
            run.return_value.stdout = str(self.root / 'download' / output.name)
            receipt = S.status(None, self.root, record, self.manifest())
        self.assertEqual(receipt['state'], 'validated')
        self.assertEqual(A.check_evidence(receipt, RELEASE, 2, 'a' * 32)['canonical_result_id'], 88)
        collected = self.root / 'results/12' / (record['workunit'] + '__file_result.json')
        collected.parent.mkdir(parents=True)
        for move_during_open in (False, True):
            output.write_bytes(DATA)
            if collected.exists():
                collected.unlink()
            if not move_during_open:
                output.rename(collected)
            original = Path.read_bytes
            def read(path):
                if path == output and move_during_open:
                    output.rename(collected)
                    raise FileNotFoundError(path)
                return original(path)
            settled = [[{**rows[0][0], 'assimilate_state': 2}], [client, {**client, 'hostid': 3, 'id': 89}], [canonical]]
            with patch.object(S, 'query', side_effect=settled), patch.object(S.subprocess, 'run') as run, \
                    patch.object(Path, 'read_bytes', read):
                run.return_value.stdout = str(self.root / 'download' / output.name)
                receipt = S.status(None, self.root, record, self.manifest())
                self.assertEqual(receipt['state'], 'validated')
                self.assertEqual(receipt['outputs'][0]['sha256'], hashlib.sha256(DATA).hexdigest())
        for field, value in [('app_version_id', 9), ('validate_state', 2), ('outcome', 3)]:
            with patch.object(S, 'query', side_effect=[rows[0], [{**client, field: value}]]):
                self.assertEqual(S.status(None, self.root, record, self.manifest())['state'], 'failed')


if __name__ == '__main__':
    unittest.main()
