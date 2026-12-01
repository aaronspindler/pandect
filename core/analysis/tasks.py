"""Queue transport; case and evidence contents are reloaded in domain services."""

from core.analysis.bulk import prepare_case_analysis_batch
from core.analysis.worker import process_run
from core.task_delivery import task


@task
def process_analysis(run_id):
    return process_run(run_id)


@task
def prepare_case_analysis(batch_id):
    return prepare_case_analysis_batch(batch_id)
