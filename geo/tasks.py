"""Queue transport passes identifiers only; services reload authorized records."""

from core.task_delivery import task
from geo.vehicle_import_jobs import process_import


@task(log_target=("VehicleLocationImport", "import_id"))
def process_vehicle_import(import_id, job_token):
    return process_import(import_id, job_token)


@task(log_target=("VehicleTripGeneration", "generation_id"))
def process_vehicle_trips(generation_id, token):
    from geo.trip_jobs import process_trips

    return process_trips(generation_id, token)


@task(log_target=("VehicleTripGeneration", "generation_id"))
def prepare_trip_addresses(generation_id, token):
    from geo.trip_jobs import prepare_addresses

    return prepare_addresses(generation_id, token)


@task(log_target=("AnalysisResult", "result_id"))
def assess_trip_address_lookup(result_id, actor_id):
    from geo.address_assessments import assess_lookup

    return assess_lookup(result_id, actor_id)


@task(log_target=("TripAddressAssessment", "assessment_id"))
def expire_trip_address_retry(assessment_id):
    from geo.address_assessments import expire_retry

    expire_retry(assessment_id)


@task(log_target=("VehicleTripGeneration", "generation_id"))
def retire_trip_snapshots(generation_id):
    from geo.trip_retention import retire_snapshots

    return retire_snapshots(generation_id)
