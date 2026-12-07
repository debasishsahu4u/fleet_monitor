import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import is_tailscale_ip, settings_request_allowed


class SettingsAccessTests(unittest.TestCase):
    def allowed(self, client='100.64.0.2', host='100.64.0.10:8766', origin='http://100.64.0.10:8766',
                site='same-origin', port=8766, bind='100.64.0.10', enabled=True):
        return settings_request_allowed(client,host,origin,site,port,bind,enabled)

    def test_tailnet_ip_boundaries(self):
        for address in ('100.64.0.0','100.127.255.255','fd7a:115c:a1e0::1'):
            self.assertTrue(is_tailscale_ip(address),address)
        for address in ('100.63.255.255','100.128.0.0','192.168.1.1','fd7b::1','localhost','not-an-ip'):
            self.assertFalse(is_tailscale_ip(address),address)

    def test_direct_settings_require_explicit_opt_in(self):
        self.assertTrue(self.allowed())
        self.assertFalse(self.allowed(enabled=False))

    def test_wildcard_loopback_and_lan_binds_never_enable_tailnet_settings(self):
        for bind in ('0.0.0.0','127.0.0.1','localhost','192.168.1.1','::'):
            self.assertFalse(self.allowed(bind=bind),bind)

    def test_only_tailnet_peers_can_manage_tailnet_listener(self):
        for client in ('192.168.1.2','10.0.0.2','203.0.113.1','127.0.0.1','not-an-ip'):
            self.assertFalse(self.allowed(client=client),client)

    def test_cross_origin_and_cross_site_are_rejected(self):
        for origin in ('https://unrelated.example','http://100.64.0.10:8765','http://100.64.0.2:8766','null'):
            self.assertFalse(self.allowed(origin=origin),origin)
        self.assertFalse(self.allowed(site='cross-site'))
        self.assertTrue(self.allowed(origin=None,site=None))  # Non-browser clients remain supported.

    def test_wrong_host_port_and_malformed_host_are_rejected(self):
        for host in ('unrelated.example:8766','100.64.0.2:8766','100.64.0.10:9999',
                     'user@100.64.0.10:8766','100.64.0.10:8766/path','100.64.0.10:8766?x=1',
                     '100.64.0.10:8766#x','100.64.0.10:bad','[invalid'):
            self.assertFalse(self.allowed(host=host,origin='http://'+host),host)

    def test_default_localhost_behavior_is_preserved(self):
        for client,host in (('127.0.0.1','localhost:8765'),('127.0.0.1','127.0.0.1:8765'),('::1','[::1]:8765')):
            self.assertTrue(self.allowed(client=client,host=host,origin='http://'+host,port=8765,bind='127.0.0.1',enabled=False))
        self.assertFalse(self.allowed(client='100.64.0.2',host='localhost:8765',origin='http://localhost:8765',port=8765,bind='127.0.0.1',enabled=False))

    def test_ipv6_tailnet_origin(self):
        host='[fd7a:115c:a1e0::10]:8766'
        self.assertTrue(self.allowed(client='fd7a:115c:a1e0::2',host=host,origin='http://'+host,bind='fd7a:115c:a1e0::10'))

    def test_opt_in_rejects_non_tailnet_bind_before_startup(self):
        server=Path(__file__).resolve().parents[1]/'server.py'
        for bind in ('0.0.0.0','127.0.0.1','localhost','192.168.1.1','::'):
            result=subprocess.run([sys.executable,str(server),'--bind',bind,'--allow-tailscale-settings'],capture_output=True,text=True,timeout=5)
            self.assertEqual(result.returncode,2,bind)
            self.assertIn('specific Tailscale IP',result.stderr)


if __name__=='__main__':unittest.main()
