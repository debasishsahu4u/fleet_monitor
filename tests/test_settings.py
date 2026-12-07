import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import validate_computer, write_config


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
        self.proc=subprocess.Popen([sys.executable,str(Path(__file__).resolve().parents[1]/'server.py'),
                                    '--config',str(self.config),'--db',str(self.root/'history.sqlite3'),'--port',str(self.port)],
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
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

    def request(self,path,payload=None,headers=None):
        data=json.dumps(payload).encode() if payload is not None else None
        req=urllib.request.Request(self.base+path,data=data,headers={'Content-Type':'application/json',**(headers or {})})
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


if __name__=='__main__':unittest.main()
