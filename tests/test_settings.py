import json
from pathlib import Path
import socket
import sqlite3
import threading
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Poller, Store, history_point, validate_computer, write_config


class SettingsValidationTests(unittest.TestCase):
    def test_remote_and_local_configuration(self):
        h = validate_computer({'name':'compute-1','ssh':'user@compute','role':'Inference','ip':'100.64.0.2'}, [])
        self.assertEqual(h['ssh'],'user@compute')
        self.assertEqual(h['label'],'compute-1')
        self.assertEqual(validate_computer({'name':'local','local':True},[])['local'],True)

    def test_rejects_duplicate_names_unsafe_destinations_and_credentials(self):
        for payload in ({'name':'COMPUTE','ssh':'compute'}, {'name':'bad/name','ssh':'compute'},
                        {'name':'new','ssh':'-oProxyCommand=bad'}, {'name':'new','ssh':'host;command'},
                        {'name':'new','ssh':'user@host command'}, {'name':'new','ssh':'host','ip':'not-an-ip'},
                        {'name':'new','ssh':'host','private_key':'never-accept-credentials'},
                        {'name':'new','local':'true'}, {'name':'new','local':True}):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    validate_computer(payload,[{'name':'compute','local':True}])

    def test_failed_atomic_save_leaves_original_file_and_cleans_temporary(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'hosts.json';original='{"hosts":[]}'
            path.write_text(original)
            with patch('server.os.replace',side_effect=OSError('Fixture: write failed')):
                with self.assertRaises(OSError):write_config(path,{'hosts':[{'name':'new'}]})
            self.assertEqual(path.read_text(),original)
            self.assertEqual(list(Path(folder).glob('.hosts.*.tmp')),[])

    def test_atomic_save_preserves_other_configuration_and_is_private(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'hosts.json'
            cfg={'interval':12,'thresholds':{'temperature_warn_c':84},'hosts':[{'name':'local','local':True}]}
            text=write_config(path,cfg)
            self.assertEqual(path.read_text(),text)
            self.assertEqual(json.loads(text),cfg)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.assertEqual(list(Path(folder).glob('.hosts.*.tmp')),[])


class SettingsAPITests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.config=self.root/'hosts.json';self.config.write_text('{"interval":10,"hosts":[]}')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));self.port=sock.getsockname()[1]
        self.start_server()

    def start_server(self):
        bootstrap="import server; server.Poller.run_once=lambda self: ({'done':1,'boot_id':'fixture','cpu_pct':12,'cpu_temp_c':45,'mem_total_mb':1024,'mem_used_mb':512,'uptime_s':10},None,0.01); server.main()"
        self.proc=subprocess.Popen([sys.executable,'-c',bootstrap,
                                    '--config',str(self.config),'--db',str(self.root/'history.sqlite3'),'--port',str(self.port)],
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,cwd=Path(__file__).resolve().parents[1])
        self.base='http://127.0.0.1:'+str(self.port)
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            if self.proc.poll() is not None:self.fail('Test server exited during startup')
            try:
                self.request('/api/status');return
            except OSError:time.sleep(.03)
        self.fail('Test server did not start')

    def tearDown(self):
        self.proc.terminate();self.proc.wait(timeout=5);self.temp.cleanup()

    def request(self,path,payload=None,headers=None,method=None):
        data=json.dumps(payload).encode() if payload is not None else None
        req=urllib.request.Request(self.base+path,data=data,headers={'Content-Type':'application/json',**(headers or {})},method=method)
        try:
            with urllib.request.urlopen(req,timeout=5) as r:return r.status,json.load(r)
        except urllib.error.HTTPError as e:
            with e:return e.code,json.load(e)

    def test_add_persists_and_appears_without_server_restart(self):
        result,h=self.request('/api/hosts',{'name':'local-test','local':True,'label':'Test local host','role':'Development'}, {'Origin':self.base})
        self.assertEqual(result,201,h)
        self.assertEqual(h['host']['status'],'waiting')
        self.assertEqual(self.request('/api/status')[1]['hosts'][0]['name'],'local-test')
        self.assertEqual(json.loads(self.config.read_text())['hosts'][0]['role'],'Development')
        self.proc.terminate();self.proc.wait(timeout=5);self.start_server()
        self.assertEqual(self.request('/api/status')[1]['hosts'][0]['name'],'local-test')
        code,error=self.request('/api/hosts',{'name':'local-test','ssh':'localhost'})
        self.assertEqual(code,400,error)
        self.assertEqual(len(json.loads(self.config.read_text())['hosts']),1)

    def test_cross_origin_rebinding_and_non_json_are_rejected(self):
        payload={'name':'local-test','local':True}
        for headers in ({'Origin':'https://unrelated.example'}, {'Host':'unrelated.example:'+str(self.port)},
                        {'Origin':self.base,'Sec-Fetch-Site':'cross-site'}):
            code,error=self.request('/api/hosts',payload,headers)
            self.assertEqual(code,403,error)
        code,error=self.request('/api/hosts',payload,{'Content-Type':'text/plain'})
        self.assertEqual(code,415,error)
        self.assertEqual(json.loads(self.config.read_text())['hosts'],[])

    def test_external_config_edits_are_not_overwritten(self):
        original='{"interval":12,"hosts":[]}'
        self.config.write_text(original)
        code,error=self.request('/api/hosts',{'name':'local-test','local':True})
        self.assertEqual(code,409,error)
        self.assertEqual(self.config.read_text(),original)
        self.assertEqual(self.request('/api/status')[1]['hosts'],[])

    def computer(self,name):
        return next(h for h in self.request('/api/hosts')[1]['hosts'] if h['name']==name)

    def add_computer(self,name='local-test',local=True):
        payload={'name':name,'label':'Original label','role':'Original role'}
        payload.update({'local':True} if local else {'ssh':'fixture-destination'})
        code,result=self.request('/api/hosts',payload)
        self.assertEqual(code,201,result)
        return self.computer(name)

    def change(self,computer,payload=None,method='PUT',headers=None):
        return self.request('/api/hosts/'+computer['name'],payload if payload is not None else {},
                            {'If-Match':computer['revision'],**(headers or {})},method)

    def wait_for_sample(self,name):
        deadline=time.monotonic()+2
        while time.monotonic()<deadline:
            host=next(h for h in self.request('/api/status')[1]['hosts'] if h['name']==name)
            if host['ok']:return host
            time.sleep(.01)
        self.fail('Fixture did not produce its first reading')

    def test_edit_changes_labels_role_and_persists_after_restart(self):
        computer=self.add_computer()
        original=self.wait_for_sample(computer['name'])
        code,result=self.change(computer,{'name':computer['name'],'local':True,'label':'Updated label','role':'Inference','ip':'127.0.0.1'})
        self.assertEqual(code,200,result)
        self.assertEqual(result['host']['label'],'Updated label')
        self.assertEqual(result['host']['role'],'Inference')
        self.assertEqual(result['host']['data'],original['data'])
        self.assertEqual(self.computer(computer['name'])['ip'],'127.0.0.1')
        self.proc.terminate();self.proc.wait(timeout=5);self.start_server()
        self.assertEqual(self.computer(computer['name'])['role'],'Inference')

    def test_rename_keeps_history_and_monitor_identity(self):
        computer=self.add_computer();self.wait_for_sample(computer['name'])
        key=json.loads(self.config.read_text())['hosts'][0]['monitor_id']
        point=history_point({'cpu_pct':88},time.time()-600)
        with sqlite3.connect(self.root/'history.sqlite3') as db:
            db.execute('INSERT INTO samples VALUES (?,?,?)',(key,int(point['ts']//60),json.dumps(point)))
        code,result=self.change(computer,{'name':'renamed-local','local':True,'label':'Renamed computer'})
        self.assertEqual(code,200,result)
        self.assertEqual(json.loads(self.config.read_text())['hosts'][0]['monitor_id'],key)
        self.assertEqual([h['name'] for h in self.request('/api/status')[1]['hosts']],['renamed-local'])
        code,history=self.request('/api/history?host=renamed-local&range=1h')
        self.assertEqual(code,200,history)
        self.assertTrue(any(p['cpu']==88 for p in history['points']))
        self.assertEqual(self.request('/api/history?host=local-test&range=1h')[0],400)

    def test_existing_configuration_without_monitor_id_keeps_history_on_rename(self):
        self.proc.terminate();self.proc.wait(timeout=5)
        self.config.write_text(json.dumps({'hosts':[{'name':'legacy-local','local':True}]}))
        store=Store(self.root/'history.sqlite3')
        store.record('legacy-local',{'data':{'cpu_pct':77}},time.time()-600,True)
        store.db.close();self.start_server()
        computer=self.computer('legacy-local')
        code,result=self.change(computer,{'name':'renamed-legacy','local':True})
        self.assertEqual(code,200,result)
        self.assertEqual(json.loads(self.config.read_text())['hosts'][0]['monitor_id'],'legacy-local')
        self.proc.terminate();self.proc.wait(timeout=5);self.start_server()
        code,history=self.request('/api/history?host=renamed-legacy&range=1h')
        self.assertEqual(code,200,history)
        self.assertTrue(any(p['cpu']==77 for p in history['points']))

    def test_connection_change_discards_old_live_readings(self):
        computer=self.add_computer();self.wait_for_sample(computer['name'])
        code,result=self.change(computer,{'name':computer['name'],'ssh':'other-fixture-destination'})
        self.assertEqual(code,200,result)
        self.assertEqual(result['host']['status'],'waiting')
        self.assertEqual(result['host']['data'],{})
        self.assertIsNone(result['host']['last_ok'])
        self.assertEqual(self.computer(computer['name'])['ssh'],'other-fixture-destination')

    def test_remove_persists_keeps_history_and_readd_has_fresh_identity(self):
        computer=self.add_computer();self.wait_for_sample(computer['name'])
        old_key=json.loads(self.config.read_text())['hosts'][0]['monitor_id']
        code,result=self.change(computer,method='DELETE')
        self.assertEqual(code,200,result)
        self.assertEqual(self.request('/api/status')[1]['hosts'],[])
        self.assertEqual(json.loads(self.config.read_text())['hosts'],[])
        with sqlite3.connect(self.root/'history.sqlite3') as db:
            self.assertGreater(db.execute('SELECT count(*) FROM samples WHERE host=?',(old_key,)).fetchone()[0],0)
        self.proc.terminate();self.proc.wait(timeout=5);self.start_server()
        self.assertEqual(self.request('/api/hosts')[1]['hosts'],[])
        self.add_computer()
        self.assertNotEqual(json.loads(self.config.read_text())['hosts'][0]['monitor_id'],old_key)

    def test_stale_edit_and_remove_are_rejected_without_overwriting(self):
        computer=self.add_computer()
        payload={'name':computer['name'],'local':True,'label':'First edit'}
        self.assertEqual(self.change(computer,payload)[0],200)
        self.assertEqual(self.change(computer,{**payload,'label':'Stale edit'})[0],409)
        self.assertEqual(self.change(computer,method='DELETE')[0],409)
        self.assertEqual(self.computer(computer['name'])['label'],'First edit')

    def test_edit_rejects_duplicate_name_and_duplicate_local_without_mutation(self):
        first=self.add_computer();second=self.add_computer('remote-test',local=False)
        self.assertEqual(self.change(second,{'name':first['name'],'ssh':'fixture'})[0],400)
        self.assertEqual(self.change(second,{'name':second['name'],'local':True})[0],400)
        self.assertEqual(len(self.request('/api/hosts')[1]['hosts']),2)

    def test_mutations_require_current_revision_and_reject_unknown_hosts(self):
        computer=self.add_computer()
        for method in ('PUT','DELETE'):
            with self.subTest(method=method):
                self.assertEqual(self.request('/api/hosts/'+computer['name'],{},method=method)[0],428)
                self.assertEqual(self.request('/api/hosts/missing',{},method=method)[0],404)

    def test_all_settings_methods_reject_cross_origin_requests(self):
        computer=self.add_computer()
        for method in ('PUT','DELETE'):
            self.assertEqual(self.change(computer,{'name':computer['name'],'local':True},method,{'Origin':'https://unrelated.example'})[0],403)
        self.assertEqual(self.request('/api/hosts',headers={'Origin':'https://unrelated.example'})[0],403)
        self.assertEqual(len(self.request('/api/hosts')[1]['hosts']),1)

    def test_settings_read_never_returns_unrecognized_configuration_fields(self):
        self.proc.terminate();self.proc.wait(timeout=5)
        self.config.write_text(json.dumps({'hosts':[{'name':'fixture','local':True,'private_key':'fixture-not-a-key'}]}))
        self.start_server()
        computer=self.computer('fixture')
        self.assertNotIn('private_key',computer)
        self.assertNotIn('monitor_id',computer)
        self.assertIn('revision',computer)

    def test_edit_and_remove_do_not_overwrite_external_config_edits(self):
        computer=self.add_computer();modified=self.config.read_text()+' '
        self.config.write_text(modified)
        self.assertEqual(self.change(computer,{'name':computer['name'],'local':True})[0],409)
        self.assertEqual(self.change(computer,method='DELETE')[0],409)
        self.assertEqual(self.config.read_text(),modified)
        self.assertEqual(len(self.request('/api/status')[1]['hosts']),1)


class PollerLifecycleTests(unittest.TestCase):
    def test_stopped_or_replaced_poller_discards_inflight_result(self):
        for stop in (True,False):
            with self.subTest(stop=stop):
                entered,release=threading.Event(),threading.Event()
                entry={'name':'fixture','data':{}}
                state={'fixture':entry};lock=threading.Lock();store=Mock()
                poller=Poller({'name':'fixture','local':True},state,lock,10,Path('unused'),'unused',store,{})
                def sample():
                    entered.set();release.wait(timeout=2)
                    return {'done':1,'cpu_pct':99},None,.01
                poller.run_once=Mock(side_effect=sample);poller.start()
                self.assertTrue(entered.wait(timeout=2))
                with lock:
                    if stop:
                        state.pop('fixture');poller.stop()
                    else:state['fixture']={'name':'fixture','data':{'cpu_pct':12}}
                release.set();poller.join(timeout=2)
                self.assertFalse(poller.is_alive())
                store.record.assert_not_called();store.event.assert_not_called()
                self.assertEqual(entry['data'],{})

    def test_stop_interrupts_stagger_before_collection(self):
        poller=Poller({'name':'fixture','local':True,'_stagger':60},{'fixture':{}},threading.Lock(),10,Path('unused'),'unused',Mock(),{})
        poller.run_once=Mock();poller.start();poller.stop();poller.join(timeout=2)
        self.assertFalse(poller.is_alive());poller.run_once.assert_not_called()


if __name__=='__main__':unittest.main()
