from core.task_delivery import task


@task(queue_name="analysis", log_target=("SherlockScan", "scan_id"))
def process_sherlock_scan(scan_id, revision=None):
    from socialmedia.sherlock_jobs import process_scan

    return process_scan(scan_id, revision)
