# MediSlot

MediSlot is an AWS-hosted doctor portal and appointment platform. The checked-in `src/init_lambda/schema.sql` and `infrastructure/cloudformation/data-stack.yml` are the authoritative data contracts for the current implementation.

## Runtime

- `src/auth` handles registration, login, refresh, and logout.
- `src/authorizer` validates access tokens and enforces patient/doctor routes.
- `src/doctor` provides doctor profile, consultation type mutation, availability, blackout, dashboard, payments, and refunds APIs. Schedule edits re-materialise slots for that doctor only.
- The doctor portal provides separate Payments and Refunds pages backed by doctor-scoped ledger endpoints; records are ledger state only, since MediSlot does not process payments or transfer refunds.
- `src/patient` provides doctor search, booking-request submission/status, appointment/payment/refund-ledger views, refund previews, and waitlist join/leave/list/accept APIs (at most five waitlists per patient). Notifications are delivered asynchronously through SNS, not a notification HTTP endpoint.
- `src/read_api` provides the shared authenticated `GET /slots` endpoint for doctor schedule (`date`) and patient availability (`doctor_id`, `date`, optional `consultation_type_id`) requests, plus the doctor consultation-type list and patient doctor-profile reads. The dedicated Lambda selects role-specific responses using authorizer context; reusable slot storage and seat rules live in `src/shared/slots.py`.
- Patient and doctor cancellations run in the Appointment Lambda. Patient cancellations release or hand the seat to the waitlist when the slot remains active. A doctor cancellation closes the entire slot to new bookings, clears its waitlist entries/offers, releases the cancelled booking, and leaves other existing appointments unchanged. Doctors can reactivate a doctor-closed future slot only while active availability still covers it and no blackout or other appointment overlaps it; its cleared waitlist is not restored. Manual closure is offered only for future slots with no bookings. Refunds are ledger entries only and no refund row is written for a 0% refund; payments are recorded as `SUCCESS` with method `PREPAID` when the booking is confirmed (MediSlot has no payment gateway, so this is a ledger record). The database initializer converts older `INITIATED` rows once. Free consultations (fee 0) create no payment row.
- `src/shared/notifications.py` publishes domain events to the custom `MediSlot-Events-{environment}` EventBridge bus. The notification dispatcher persists each notification in DynamoDB and publishes formatted plain-text email through the filtered SNS topic. New accounts are subscribed after registration; SNS sends the subscription confirmation email, and delivery starts after the user confirms. Existing accounts must be subscribed once and confirm their subscription.
- `src/slot_materialiser` reconciles the next 30 local calendar days in `MediSlot-Slots-*` for one doctor after schedule edits and for all doctors at the daily EventBridge schedule. Overlapping runs are safe because every slot write is conditional. Blackout, doctor-closed, and obsolete availability slots remain visible with `is_active=false`, and reconciliation never modifies slots with booked seats.
- `src/ec2_app` is the Flask portal served directly by EC2 Nginx over HTTPS, with Gunicorn bound to localhost. Shared browser time and INR formatting helpers are in `src/ec2_app/static/js/shared.js`. A stable Elastic IP is assigned by the EC2 portal stack.
- RDS and DynamoDB key/index definitions are in `infrastructure/cloudformation/data-stack.yml`. Slot IDs are deterministic `<consultation_type_id>#<start_epoch>` values. The current Slots table is the versioned `MediSlot-Slots-v2-{environment}` table, using `doctor_id` and `slot_sk` (`<start_epoch>#<consultation_type_id>`) as its primary key, `gsi_type_time` for single-slot lookup, and `gsi_doctor_time` (`doctor_id`, `start_time`) for schedule queries. The legacy Slots v1 table and exports remain provisioned until its data is backed up and downstream stack imports are verified; the current application uses v2.
- Booking uses the existing DynamoDB Slots and Idempotency tables plus the FIFO `MediSlot-Booking-{environment}.fifo` queue; it does not add RDS tables. The API requires an `Idempotency-Key`, stores the request in the existing idempotency table, and returns `202 Accepted`. The worker serializes requests by `doctor_id#slot_sk` and atomically reserves a slot and marks the request as reserved using a DynamoDB transaction before it writes the appointment and payment in one RDS transaction. Stable appointment IDs let redelivered SQS messages recover after an RDS commit without reserving another seat or creating a duplicate appointment.
- Reschedule POSTs also require an `Idempotency-Key` and store the request hash plus the stable Step Functions execution name and input in that same table for 30 days. Retrying the same key and payload reuses the same execution; reusing the key with a different payload returns `409`. This deduplicates reschedule requests, not individual Step Functions task retries.
- A patient may have at most three future `PENDING` or `CONFIRMED` appointments with the same doctor. The booking worker checks this limit under a patient-row lock so parallel booking requests cannot exceed it. DynamoDB Slots `booked_count` and `held_count` track seat reservations; `held_count` protects waitlist offers while a freed seat is handed to the next patient. Because DynamoDB and RDS do not share a transaction, a failed worker can leave a reserved seat while its message is retried or held in the DLQ; the dedicated DLQ processor compensates stuck requests. Queue processing is asynchronous; clients poll `GET /patients/me/booking-requests/{request_id}` for `PENDING`, `CONFIRMED`, or `DECLINED`. Idempotency records contain only `user_id`, `scope_key`, `request_hash`, `status`, `patient_id`, `doctor_id`, `consultation_type_id`, `appointment_datetime`, `slot_reserved`, `appointment_id`, `result_message`, `expires_at`, and `updated_at`.

## Milestone 6 Components

Successful logins also synchronize the SNS `user_id` filter on confirmed email subscriptions, including existing subscriptions, so topic notifications are delivered only to their intended account.

| Component | Owns | Triggered by |
|---|---|---|
| `src/appointment` | appointment status, refunds, payment settlement | cancel (both roles), complete, no-show, reschedule start/status |
| `statemachine/reschedule.asl.json` + `src/reschedule` | seat moves and the appointment time during a reschedule | `POST /patients/me/appointments/{id}/reschedule` |
| `src/booking_worker/handler.py` | seat reservation, appointment and payment creation | FIFO booking queue |
| `src/booking_worker/dlq_handler.py` | compensation of stuck bookings | booking DLQ |
| `src/waitlist_promoter` | hold offers, waitlist entries | `SlotSeatFreed`, `WaitlistOfferExpired` via a single-group FIFO queue (one seat at a time) |
| `src/waitlist_sweeper` | offer expiry | EventBridge Scheduler, every minute |
| `src/reminder` | 24h/2h reminder stamps, automatic `NO_SHOW` | EventBridge Scheduler, every 15 minutes |
| `src/slot_materialiser` | Slots table | doctor edits (one doctor), daily at 00:00 IST (all doctors) |
| `src/notification_dispatcher` | Notifications table (dispatch log), SNS email publish | notification queue fed by EventBridge |

- **Events.** Appointment and waitlist email events publish to the `MediSlot-Events-{environment}` bus and route through the notification queue to SNS. This includes booking, cancellation, rescheduling, completion, no-show, 24-hour and 2-hour reminders, slot offers, offer expiry/acceptance, and waitlist join/removal. `SlotSeatFreed` and `WaitlistOfferExpired` also route to the waitlist promoter. Each queue has its own DLQ and CloudWatch alarm. The dispatch log keys every notification by `event_key#detail-type#recipient`.
- **Waitlist.** An offer is only created for a held seat when the slot starts more than one hour from the current time; cancellations within the final hour release the seat without promoting a waiter. Patients can accept or decline an active offer; declining removes the offer and passes the held seat to the next eligible waiter. The promoter skips a held seat that already has a live offer, so one freed seat produces at most one live offer even if events are duplicated. Held seats are not bookable. Adding a blackout or closing a slot from the doctor schedule removes that slot's waitlist entries and offers. A doctor cancellation closes the whole slot; already-booked appointments in it remain unchanged. The slot stays closed through materialization. Offer hold time is the `/MediSlot/{environment}/waitlist/hold-seconds` SSM parameter (900 seconds by default).
- **Reschedule saga.** Validate, claim target seat, move the RDS row, release the original seat. If the release fails after retries, the saga reverts the row and releases the target seat, ending in `RescheduleCompensated`. Limits: same doctor, at most two reschedules, until six hours before the visit. Fault injection (`fail_at: "release_original"`) is honoured only when the stack runs with `EnableFaultInjection=true` (dev and test in CI; never prod).
- **Email.** SNS email subscriptions do not require a domain. Signup starts a filtered subscription for the account’s `user_id`; SNS sends the subscription confirmation email. Confirm it to receive later appointment and waitlist messages. Notification messages are readable text, not JSON.
- **Waitlist code ownership.** `src/shared/waitlist.py` holds only what several Lambdas use: table access, `hand_over_freed_seat`, `patient_holds_slot`, and `publish_waitlist_email`. Join, leave, list, accept and decline live in `src/patient/waitlist_actions.py`, offer creation in `src/waitlist_promoter`, and expiry in `src/waitlist_sweeper`.
- **Networking.** Lambdas run in private subnets and reach EventBridge, Step Functions, and SNS through the `events`, `states`, and `sns` interface endpoints in the Network stack.
- **Shared layer.** `src/shared/slots.py` owns slot-table access and transformations; `src/shared/refunds.py` owns refund policy calculations. PyMySQL and Powertools are installed once in the shared Lambda layer. The initializer and EC2 portal remain standalone and package their own dependencies.

## Observability

- **One utility:** `src/shared/observability.py`, built on AWS Lambda Powertools, which is pip-installed into the shared layer from `src/shared/layer-requirements.txt`. Every handler is wrapped with `@instrument`.
- **Logs** are JSON. They include `correlation_id`, `service` (from `MEDISLOT_SERVICE`), `function_name` and `xray_trace_id`. Existing `logging.getLogger` calls go through the same formatter.
- **Correlation IDs** start in the portal (`X-Correlation-Id`, echoed in responses) or at API Gateway. They travel in the booking SQS body, every EventBridge `detail.correlation_id` and the reschedule saga input.
- **Tracing:** X-Ray is active on API Gateway, every Lambda and the reschedule state machine, and every role can write traces.
- **Metrics** go to the `medislot` namespace with an `Environment` dimension. Bounded extra dimensions are `Tier`, `Initiator` and `Source`.
  - LoginSuccesses, LoginFailures, TokenValidationRejections
  - AppointmentsBooked, BookingsRejectedFull, BookingConflictRetries
  - ReschedulesSucceeded, CompensationPathEntries, ReschedulesCompensated
  - CancellationsByTier, RefundAmountTotal
  - WaitlistPromotions, WaitlistOffersAccepted, WaitlistOffersDeclined, OffersExpired
  - NotificationsDispatched
  - BookingDlqProcessingFailures, WaitlistPromotionFailures
  - SeatHandoverFailures, SeatHandoverEventFailures
  - Event counts, emitted when each event happens:
    - SlotSeatsOpened (materialiser creates a bookable slot)
    - SeatsHeld (a seat is held for the waitlist)
    - AppointmentsCompleted
    - NoShows (doctor-marked or automatic)
  - Rates are computed on the dashboard with metric math over the same period, never by averaging stored percentages:
    - booked share of opened seats = booked / opened
    - no-show rate = no-shows / (no-shows + completed)
- **Monitoring stack:** `infrastructure/cloudformation/monitoring-stack.yml` (stack `MediSlot-Monitoring-{env}`) owns:
  - the `medislot-operations-{env}` dashboard
  - all alarms: DLQ depth ×3, compensation, Slots conditional failures, API 5XX rate, RDS CPU > 70%, Lambda error rate per critical function, throttles, booking queue age, RDS storage, API p99 latency, reschedule failures
  - the `MediSlot-Alarms-{env}` SNS topic with an email subscription
  
  Do not create alarms in the console.

## Tests

- `pytest tests/unit` runs on every push without AWS access.
- `tests/integration` holds Mandatory Test 3 (reschedule compensation) and Mandatory Test 4 (waitlist exclusivity). They run against the deployed dev/test stack after deployment and fail the workflow if skipped. They need the GitHub environment secrets `MEDISLOT_TEST_DOCTOR_ID` (a verified doctor) and `MEDISLOT_TEST_CONSULTATION_TYPE` (that doctor's capacity-1 consultation type with availability more than eight hours ahead).

## Deployment

The GitHub Actions workflow deploys Network, Data, IAM, initializes the database schema and sample registration catalogs, then deploys the SAM application and EC2 portal. A push deploys to `dev`; `workflow_dispatch` can select `dev`, `test`, or `prod`. The sample hospitals are fictional; replace them with the real provider catalog before production use.

The parameter JSON bundles and `infrastructure/scripts/cloudformation-parameters.sh` are restored under `infrastructure/cloudformation/parameters/` and `infrastructure/scripts/`. They are not wired into the current deployment workflow, which uses inline overrides; reconcile their parameter keys with the current templates before using them for deployment.

Configure these GitHub environment secrets:

- `AWS_DEPLOYMENT_ROLE_ARN`: role assumed by the workflow. It needs CloudFormation deployment permissions, permission to write/delete the database SecureString parameter, and permission to upload SAM Lambda and EC2 artifacts to the environment's reports bucket.
- `MEDISLOT_DB_MASTER_PASSWORD`: password for the RDS master account.
- `AWS_REGION`: optional; defaults to `ap-south-1`.
- `ALARM_EMAIL`: receives CloudWatch alarm notifications. Confirm the SNS subscription email once after the first deploy.

The deployment workflow creates `/MediSlot/{environment}/auth/jwt-secret` as a SecureString if it is missing, and preserves an existing signing key across deployments. It writes the RDS master password to `/MediSlot/{environment}/database/master-password-secure` and creates `/MediSlot/{environment}/database/application-credentials` as a JSON SecureString with username `medislot_admin` and that password. The application currently uses this same RDS administrator account; configure a dedicated least-privilege database user for production. The application stack creates the environment-specific refund policy parameter. The workflow invokes the database initializer after deploying it; slot materialisation runs on its scheduled trigger and when doctors edit availability. The EC2 website does not require app-specific SSM parameters: bootstrap generates its Flask session key and a self-signed TLS certificate locally.

For a first deployment, deploy the Network stack first and read its `PortalElasticIp` output:

```powershell
aws cloudformation deploy --template-file infrastructure/cloudformation/network-stack.yml --stack-name MediSlot-Network-dev --parameter-overrides Environment=dev
$portalIp = aws cloudformation describe-stacks --stack-name MediSlot-Network-dev --query "Stacks[0].Outputs[?OutputKey=='PortalElasticIp'].OutputValue | [0]" --output text
```

No additional SSM setup is needed for the portal. Bootstrap creates a self-signed certificate containing `$portalIp` as an IP SAN and a random Flask secret stored locally with mode `0600`. Browsers will show a certificate trust warning; use the browser's advanced option to continue for development. For a trusted, warning-free public site, later replace this with a certificate from a trusted issuer.

The portal accepts public HTTPS on TCP 443 only. It does not expose SSH or the Gunicorn port. Manage the instance with AWS Systems Manager Session Manager (`aws ssm start-session --target INSTANCE_ID --region AWS_REGION`); the instance role includes `AmazonSSMManagedInstanceCore`. The stack does not create Route 53 records.

The EC2 stack downloads a versioned ZIP from the private reports bucket during instance bootstrap. CloudFormation waits up to 30 minutes for Nginx, Gunicorn, and `/healthz` to pass before marking the instance created; bootstrap output is written to `/var/log/medislot-bootstrap.log` and the EC2 console. Its health endpoint is `/healthz`; the stack output and deployment log include the HTTPS portal URL.

## Python dependencies

```text
PyJWT==2.10.1
bcrypt==4.2.1
PyMySQL==1.1.1
boto3>=1.35.0,<2.0.0
pytest>=8.0.0,<9.0.0
```