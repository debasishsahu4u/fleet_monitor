import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Store, alerts_for, enrich, parse, public_host


class MonitoringTests(unittest.TestCase):
    def test_parser_keeps_structured_telemetry_and_rejects_bad_json(self):
        d = parse('cpu_pct=12.5\nboot_id=001\nprocesses_json=[{"pid":1,"name":"worker"}]\nvolumes_json=oops\ngpu_pct=nan\ndone=1')
        self.assertEqual(d['cpu_pct'], 12.5)
        self.assertEqual(d['boot_id'], '001')
        self.assertEqual(d['processes'][0]['name'], 'worker')
        self.assertNotIn('volumes', d)
        self.assertNotIn('gpu_pct', d)
        self.assertEqual(d['done'], 1)

    def test_rate_requires_matching_boot_and_monotonic_counter(self):
        previous = {'last_ok':100,'data':{'boot_id':'a','swap_in_bytes_total':1048576}}
        self.assertEqual(enrich({'boot_id':'a','swap_in_bytes_total':3145728},previous,102)['swap_in_mb_s'],1)
        for data in ({'boot_id':'b','swap_in_bytes_total':3145728},{'boot_id':'a','swap_in_bytes_total':0}):
            self.assertNotIn('swap_in_mb_s',enrich(data,previous,102))
        self.assertNotIn('swap_in_mb_s',enrich({'boot_id':'a','swap_in_bytes_total':3145728},previous,300))

    def test_stale_data_never_produces_fresh_resource_alerts(self):
        s={'ok':True,'last_ok':10,'data':{'cpu_temp_c':99}}
        self.assertEqual([a['key'] for a in alerts_for(s,100,10)],['stale'])
        s['ok']=False;s['error']='timeout'
        self.assertEqual([a['key'] for a in alerts_for(s,100,10)],['offline'])

    def test_gpu_busy_is_informational_and_swap_allocation_is_not_activity(self):
        s={'ok':True,'last_ok':100,'data':{'gpu_pct':99,'cpu_temp_c':50,'swap_used_mb':20000}}
        alerts=alerts_for(s,101,10)
        self.assertEqual(alerts,[{'key':'gpu_busy','severity':'info','message':'GPU busy (99%)'}])

    def test_warning_thresholds_and_actual_pressure(self):
        s={'ok':True,'last_ok':100,'data':{'cpu_temp_c':82,'mem_total_mb':100,'mem_used_mb':90,'memory_pressure':'critical','volumes':[{'mount':'/','pct':96}]}}
        a={x['key']:x for x in alerts_for(s,101,10)}
        self.assertEqual(a['cpu_temp_c']['severity'],'warning')
        self.assertEqual(a['pressure']['severity'],'critical')
        self.assertEqual(a['disk:/']['severity'],'critical')
        self.assertNotIn('cpu_temp_c',{x['key'] for x in alerts_for(s,101,10,{'temperature_warn_c':85})})

    def test_public_status_reports_missing_intervals_and_alert_duration(self):
        s={'name':'x','ok':True,'last_ok':100,'data':{},'hist':{},'alert_since':{'stale':120}}
        h=public_host(s,160,10,{})
        self.assertEqual(h['status'],'stale')
        self.assertEqual(h['missed_samples'],5)
        self.assertEqual(h['alerts'][0]['since'],120)

    def test_history_persists_merges_minute_peaks_and_growth_waits_for_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'history.db'; store=Store(path)
            s={'data':{'cpu_pct':95,'boot_id':'a','volumes':[{'device':'d','mount':'/','used_mb':100,'free_mb':900}]},'last_ok':3600}
            store.record('x',s,3600,True)
            s['data']['cpu_pct']=10
            store.record('x',s,3610,True)
            points=store.history('x',3600,3620)
            self.assertEqual(len(points),1)
            self.assertEqual(points[0]['cpu'],52.5)
            self.assertEqual(points[0]['cpu_peak'],95)
            reopened=Store(path)
            self.assertEqual(reopened.load('x')['data']['cpu_pct'],10)
            d={'volumes':[{'device':'d','mount':'/','used_mb':200,'free_mb':800}]}
            self.assertNotIn('growth_mb_h',enrich(json.loads(json.dumps(d)),{},4000,store,'x')['volumes'][0])
            later=enrich(d,{},7210,store,'x')['volumes'][0]
            self.assertAlmostEqual(later['growth_mb_h'],100,delta=1)
            self.assertAlmostEqual(later['days_to_full'],.3,delta=.1)

    def test_read_only_volumes_do_not_raise_capacity_warnings(self):
        s={'ok':True,'last_ok':100,'data':{'cpu_temp_c':50,'volumes':[{'mount':'/image','pct':100,'read_only':True}]}}
        self.assertEqual(alerts_for(s,101,10),[])

    def test_store_records_only_successful_history_and_reliability_events(self):
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder)/'h.db')
            store.record('x',{'data':{'cpu_pct':10}},100,False)
            self.assertEqual(store.history('x',3600,110),[])
            store.event('x',101,'restart','Restart detected')
            self.assertEqual(store.events('x')[0]['kind'],'restart')
            store.record('x',{'data':{'cpu_pct':10}},100,True)
            store.record('x',{'data':{'cpu_pct':20}},9*86400,True)
            self.assertEqual(len(store.history('x',10*86400,9*86400)),1)


if __name__ == '__main__':
    unittest.main()
