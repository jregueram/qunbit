from concurrent.futures import Future, ThreadPoolExecutor
from unittest.mock import Mock, patch

from paper_trading import hybrid_allocation as ha


def test_full_batch_reuses_pending_and_recovers_capacity():
    pool = Mock()
    pool.submit.side_effect = lambda *_: Future()
    with patch.object(ha, "_jobs", {}), patch.object(ha, "_pool", pool):
        with ThreadPoolExecutor(max_workers=4) as readers:
            jobs = list(readers.map(lambda i: ha._job(i, str(i)), range(8)))
        assert all(isinstance(j, Future) for j in jobs)
        assert ha._job(8, "8") is None
        assert ha._job(2, "2") is jobs[2]
        assert pool.submit.call_count == 8
        jobs[0].set_result(1)
        assert ha._job(8, "8") is not None
        assert ha._job(0, "0").result() == 1
        assert pool.submit.call_count == 9
