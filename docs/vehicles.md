# Vehicles

Vehicles are investigator-maintained case records. Reported plates and VINs
establish neither ownership nor identity. Investigators can link location
evidence explicitly to a vehicle in the same case.

## Investigator workflow

Open **Vehicles** in the case navigation. On smaller screens, open **Menu** first.
Owners and editors can **Add vehicle** with at
least one make, model, plate or VIN. All case members can browse 25 records
per page and filter the directory locally by make, model, year, plate, VIN,
color or notes. The directory shows the reported plate or a VIN suffix when
the plate is unavailable. Return links retain the search and page during
record changes. The full-page edit form links
back to the selected vehicle.

**Edit vehicle** corrects reported details. Stale forms preserve the draft beside
all current details and require **Save reviewed changes**; deleted records cannot
be recreated. Case reassignment is unsupported.

The vehicle page shows reported identifiers alongside location and trip history
on wide screens and above it on narrow screens.
**Record details** holds saved read-only notes, component fields, and timestamps.
Owner-only **Delete vehicle** is visible below that disclosure and opens the
separate confirmation.

Only owners can delete individual vehicles after named confirmation. Retained
locations, including archived observations, and CSV imports that reference the
vehicle block deletion. Both the upload selection and reviewed assignments
count, including imports where every row was skipped as a duplicate.
The deletion page links to those records. It distinguishes observation times
from import creation times. An observation with no recorded time shows a short
record ID. A change to the vehicle after the page opens requires reviewing
its current details and confirming again.
Whole-case deletion removes vehicles and observations together.

Details paginate active locations and linked CSV imports separately at 25 per
page. The deletion review also lists archived blockers on its own pages.
Selectors distinguish matching descriptions with the reported plate or VIN
suffix and use a short record reference for remaining ties. When recording a
vehicle location in a case without vehicles, adding one returns to the form
with that vehicle selected. Owners and editors have
**Add a location** and **Import vehicle locations** beside **Edit vehicle**.
Both preselect the current vehicle. Review CSV asset associations explicitly.
See [CSV imports](vehicle-location-imports.md) for formats, limits and recovery.

## Automatic trips

Details show the latest dated active location, its time, and a link to the
evidence. **Show observations** lists active reported locations,
including undated records. **Back to vehicle** on an original opened from
this list expands the matching observation page and returns to that row.
The latest dated observation links back to reported locations. A trip endpoint
links back to its trip row and keeps the current observation page. If you opened
the vehicle from case search, **Back to case search** returns to the local results.
Below the locations, the vehicle shows up to five
recent possible trips. **See all trips** opens Trips when the vehicle has more
than five. **Jump to date** opens the date control. Both links preselect the
vehicle. Each trip links to its paginated source observations. See
[Trips and the investigation map](maps.md).

Processing shows rebuild progress and recovery. See [trip preparation and
map interpretation](maps.md#processed-vehicle-trips).

## Fields and validation

PostgreSQL requires a non-whitespace make, model, plate, or VIN, including bulk
writes; year/color/notes alone are insufficient. Optional years range from 1–9999.
Partial/historical identifiers are accepted and need not be unique within or
across cases. There is no country-specific plate validation, VIN verification,
normalization, ownership lookup, or merging.

Notes remain read-only. Timestamps/admin history are not versioned evidence or
vehicle-assertion history. The [model](../vehicle/models.py) owns fields/constraints;
trusted ORM callers must call `full_clean()` before saving for field validation.

## Django admin and authorization

Use `/admin/` → **Vehicles** under the [shared gates](cases.md#django-admin) and
`vehicle` permissions. Deletion requires ownership and `vehicle.delete_vehicle`.
Retained observations and CSV references block deletion. Existing case, notes,
and timestamps are read-only.

Jobs, exports and other ORM callers enforce current case access themselves.

## Migration and scope

`vehicle` owns the entity table. `geo` owns location evidence, imports, maps and
location analysis. Follow the [in-place upgrade procedure](operations.md#upgrades-and-hosted-deployment)
for existing domain-app databases. For older databases, check the
[schema baseline](architecture.md#primary-keys-and-the-initial-schema).
