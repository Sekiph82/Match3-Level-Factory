"""Real isolated subprocess baseline and fail-closed budget behavior."""
from __future__ import annotations
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
import subprocess
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from bounded_benchmark import HARD_CPU_TIME_LIMIT_SECONDS, HARD_MEMORY_LIMIT_BYTES, run_bounded_baseline
from hard_process_limits import BoundedProcessOutcome, run_limited_worker

LIMITS={'backend':'test_hard_limit_backend','hardCpuRateCap':True,
        'cpuTimeLimitSeconds':5,'hardMemoryLimit':True,
        'committedMemoryLimitBytes':512*1024*1024,
        'peakCommittedProcessBytes':8*1024*1024,
        'processUserCpuTime100ns':100_000,'processKernelCpuTime100ns':100_000}

# Exit code hard_process_limits passes to TerminateJobObject when the CPU-time
# watchdog fires (the wall-clock timeout path uses 0xE0000001).
CPU_BUDGET_KILL_EXIT_CODE=0xE0000002
# Wall-clock timeout is only a safety net for the CPU-budget probes; it must be far
# above the expected kill time even when the pinned worker core is contended.
WALL_CLOCK_SAFETY_NET_SECONDS=120
CONTENTION_HOGS=10  # old 8 s bound times out at this contention (0.5-0.6 s CPU)
_CPU_SPIN='import sys; sys.stdin.readline(); value=0\nwhile True: value+=1'

def limited(returncode=0,stdout='',stderr='',timed_out=False,limits=None):
    return BoundedProcessOutcome(returncode,stdout,stderr,timed_out,dict(limits or LIMITS))

class BoundedBaselineTests(unittest.TestCase):
    def test_real_worker_fixed_seed_perf_observation(self):
        result=run_bounded_baseline(iterations=5,timeout_seconds=10)
        self.assertEqual(len(result['results']),3)
        self.assertTrue(result['hardCpuTimeBudgetEnforced'])
        self.assertTrue(result['hardMemoryBudgetEnforced'])
        self.assertEqual(result['hardCpuTimeBudgetSecondsPerWorker'],HARD_CPU_TIME_LIMIT_SECONDS)
        self.assertEqual(result['hardMemoryBudgetBytesPerWorker'],HARD_MEMORY_LIMIT_BYTES)
        self.assertFalse(result['engineGameplayBenchmark'])
        self.assertFalse(result['releaseAuthorized'])
        self.assertEqual(result['engineStatus'],'BLOCKED_ENG_M24')
        for item in result['results']:
            self.assertTrue(item['wallClockTimeoutEnforced'])
            self.assertIn(item['status'],('OBSERVED_WITHIN_BUDGET','OBSERVED_OVER_BUDGET'))
            self.assertEqual(item['seed'],712)
            self.assertEqual(item['inputDraftSha256'],
              'fffe76265e590a787b3e1284a2960b378c88df3f0f5260f3d10faf639d5c794d')
            self.assertGreaterEqual(item['p95Ms'],0)
            self.assertGreaterEqual(item['tracemallocPeakBytes'],0)
            self.assertTrue(item['hardCpuTimeBudgetEnforced'])
            self.assertTrue(item['hardMemoryBudgetEnforced'])
            self.assertGreater(item['processPeakCommittedBytes'],0)
            self.assertLessEqual(item['processPeakCommittedBytes'],HARD_MEMORY_LIMIT_BYTES)
            self.assertLessEqual(item['processUserCpuTimeSeconds']+item['processKernelCpuTimeSeconds'],
                                 HARD_CPU_TIME_LIMIT_SECONDS)

    def test_timeout_does_not_count_as_pass(self):
        with patch('bounded_benchmark.run_limited_worker',return_value=limited(None,timed_out=True)):
            result=run_bounded_baseline(iterations=5,timeout_seconds=.1)
        self.assertEqual([r['status'] for r in result['results']],['UNKNOWN_TIMEOUT_KILLED']*3)
        self.assertFalse(result['releaseAuthorized'])

    def test_nonzero_worker_exit_does_not_count_pass(self):
        with patch('bounded_benchmark.run_limited_worker',return_value=limited(1)):
            result=run_bounded_baseline(iterations=5)
        self.assertEqual([r['status'] for r in result['results']],['UNKNOWN_WORKER_FAILURE']*3)

    def test_json_with_wrong_shape_or_invalid_metrics_does_not_crash_or_pass(self):
        for payload in ('[]', 'null', '{"operation":"features"}',
                        '{"medianMs":0,"p95Ms":NaN,"worstMs":1,"tracemallocPeakBytes":0}',
                        '{"medianMs":0,"p95Ms":1,"worstMs":' + ('9' * 400) + ',"tracemallocPeakBytes":0}'):
            with self.subTest(payload=payload),patch('bounded_benchmark.run_limited_worker',return_value=limited(stdout=payload)):
                result=run_bounded_baseline(iterations=5)
            self.assertEqual([r['status'] for r in result['results']],
                             ['UNKNOWN_UNTRUSTED_RESULT']*3)

    def test_worker_result_must_match_pinned_fixture_hash(self):
        results=[]
        for operation in ('features','canonical_hash','structural_compare'):
            body={'operation':operation,'iterations':5,'seed':712,
                  'runtimeEngineSimulation':False,'resultStillPrototypeOnly':True,
                  'inputDraftSha256':'0'*64,'medianMs':1,'p95Ms':1,'worstMs':1,
                  'tracemallocPeakBytes':10}
            results.append(limited(stdout=json.dumps(body)))
        with patch('bounded_benchmark.run_limited_worker',side_effect=results):
            result=run_bounded_baseline(iterations=5)
        self.assertEqual([item['status'] for item in result['results']],
                         ['UNKNOWN_UNTRUSTED_RESULT']*3)

    def test_duplicate_json_properties_are_rejected(self):
        with patch('bounded_benchmark.run_limited_worker',return_value=limited(
                stdout='{"operation":"features","operation":"canonical_hash"}')):
            result=run_bounded_baseline(iterations=5)
        self.assertEqual([item['status'] for item in result['results']],
                         ['UNKNOWN_MALFORMED_RESULT']*3)

    @unittest.skipUnless(sys.platform=='win32','Windows Job Object enforcement probe.')
    def test_windows_job_object_rejects_commit_over_budget_process(self):
        allocation_bytes=128*1024*1024
        outcome=run_limited_worker([sys.executable,'-c',
            'import sys; sys.stdin.readline(); payload=bytearray(' + str(allocation_bytes) + '); print(len(payload))'],
            timeout_seconds=8,env=dict(__import__('os').environ),
            memory_limit_bytes=32*1024*1024,cpu_time_limit_seconds=3)
        self.assertFalse(outcome.timed_out)
        self.assertEqual(outcome.limits['backend'],'windows_job_object')
        self.assertTrue(outcome.limits['hardMemoryLimit'])
        self.assertNotEqual(outcome.returncode,0)
        self.assertLessEqual(outcome.limits['peakCommittedProcessBytes'],32*1024*1024)

    def _assert_cpu_budget_kill(self, outcome):
        # The CPU-time watchdog, not the wall-clock safety net, must stop the worker.
        self.assertFalse(outcome.timed_out)
        self.assertTrue(outcome.cpu_limit_exceeded)
        self.assertEqual(outcome.returncode,CPU_BUDGET_KILL_EXIT_CODE)
        self.assertEqual(outcome.limits['backend'],'windows_job_object')
        self.assertTrue(outcome.limits['hardCpuRateCap'])
        cpu_seconds=(outcome.limits['processUserCpuTime100ns']+
                     outcome.limits['processKernelCpuTime100ns'])/10_000_000
        self.assertGreaterEqual(cpu_seconds,1.0)
        self.assertLessEqual(cpu_seconds,1.5)

    @unittest.skipUnless(sys.platform=='win32','Windows Job Object enforcement probe.')
    def test_windows_job_object_stops_cpu_over_budget_process(self):
        # The worker is pinned to one core under a hard CPU-rate cap, so on a loaded
        # host it may need many wall seconds to accrue 1 s of CPU time. The old 8 s
        # wall timeout therefore raced host load (observed: 0.5-0.6 s CPU in 8 s with
        # the core contended, timed_out=True) instead of testing the CPU budget.
        outcome=run_limited_worker([sys.executable,'-c',_CPU_SPIN],
            timeout_seconds=WALL_CLOCK_SAFETY_NET_SECONDS,env=dict(__import__('os').environ),
            memory_limit_bytes=HARD_MEMORY_LIMIT_BYTES,cpu_time_limit_seconds=1)
        self._assert_cpu_budget_kill(outcome)

    @unittest.skipUnless(sys.platform=='win32','Windows Job Object enforcement probe.')
    def test_windows_cpu_budget_kill_survives_contention_on_worker_core(self):
        # Regression for the load-sensitive failure: saturate the exact core the job
        # pins the worker to, then require the CPU kill (not the timeout) to fire.
        import ctypes
        kernel32=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel32.GetCurrentProcess.restype=ctypes.c_void_p
        kernel32.OpenProcess.restype=ctypes.c_void_p
        kernel32.OpenProcess.argtypes=[ctypes.c_uint32,ctypes.c_int,ctypes.c_uint32]
        kernel32.SetProcessAffinityMask.argtypes=[ctypes.c_void_p,ctypes.c_size_t]
        kernel32.GetProcessAffinityMask.argtypes=[ctypes.c_void_p,ctypes.POINTER(ctypes.c_size_t),
                                                  ctypes.POINTER(ctypes.c_size_t)]
        kernel32.CloseHandle.argtypes=[ctypes.c_void_p]
        process_mask,system_mask=ctypes.c_size_t(),ctypes.c_size_t()
        self.assertTrue(kernel32.GetProcessAffinityMask(kernel32.GetCurrentProcess(),
                        ctypes.byref(process_mask),ctypes.byref(system_mask)))
        worker_core=process_mask.value & -process_mask.value
        hogs=[]
        def stop_hogs():
            # Each hog is stopped independently so one failure cannot leak the rest.
            for hog in hogs:
                try:
                    hog.kill()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    hog.wait(timeout=30)
                except Exception:  # noqa: BLE001
                    pass
        self.addCleanup(stop_hogs)
        for _ in range(CONTENTION_HOGS):
            hog=subprocess.Popen([sys.executable,'-c','value=0\nwhile True: value+=1'],
                                 stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            hogs.append(hog)
            handle=kernel32.OpenProcess(0x0200|0x0400,0,hog.pid)
            self.assertTrue(handle)
            try:
                self.assertTrue(kernel32.SetProcessAffinityMask(handle,worker_core))
            finally:
                kernel32.CloseHandle(handle)
        outcome=run_limited_worker([sys.executable,'-c',_CPU_SPIN],
            timeout_seconds=WALL_CLOCK_SAFETY_NET_SECONDS,env=dict(__import__('os').environ),
            memory_limit_bytes=HARD_MEMORY_LIMIT_BYTES,cpu_time_limit_seconds=1)
        self._assert_cpu_budget_kill(outcome)

    def test_invalid_budgets_do_not_start_worker(self):
        with self.assertRaises(ValueError):run_bounded_baseline(iterations=0)
        with self.assertRaises(ValueError):run_bounded_baseline(timeout_seconds=0)
        with self.assertRaises(ValueError):run_bounded_baseline(per_operation_budget_ms=float('nan'))

if __name__=='__main__':unittest.main()
