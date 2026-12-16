const DOCTORS_PER_PAGE = 8;
const AVAILABILITY_WINDOW_DAYS = 30;
const PENDING_BOOKING_STORAGE_KEY = 'medislotPendingBooking';
const PENDING_RESCHEDULE_STORAGE_KEY = 'medislotPendingReschedule';
const RESCHEDULE_CUTOFF_HOURS = 6;
const MAX_RESCHEDULES = 2;
let doctorPage = 1;
let doctorTotal = 0;
let selectedDoctor = null;
let selectedConsultation = null;
let selectedSlot = null;
let availabilityWeek = 0;
let availabilityStart = null;
let currentWeekSlots = [];
let patientAppointments = [];
let activeBookingRequestId = sessionStorage.getItem('medislotPendingBookingRequest');

async function initializePatientProfile() {
    const form = document.getElementById('patientProfileForm');
    if (!form) return;

    try {
        const data = await fetchJson('/api/patient/profile');
        const patient = data.patient || {};
        const fields = profileFields();
        fields.forEach(field => {
            const element = document.getElementById(field);
            const key = element.name || field;
            element.value = patient[key] || '';
        });
        document.getElementById('email').value = patient.email || '';
        setPatientName([patient.first_name, patient.last_name].filter(Boolean).join(' '));
        document.getElementById('patientProfileHeading').textContent =
            [patient.first_name, patient.last_name].filter(Boolean).join(' ') || 'My profile';
        document.getElementById('patientProfileAvatar').textContent =
            `${patient.first_name?.[0] || ''}${patient.last_name?.[0] || ''}`.toUpperCase() || 'P';

        const editButton = document.getElementById('editPatientProfile');
        const cancelButton = document.getElementById('cancelPatientProfileEdit');
        const actions = document.getElementById('patientProfileActions');
        const saveButton = document.getElementById('savePatientProfile');
        let originalValues = profileValues(form);
        const setEditing = (editing) => {
            fields.forEach(field => {
                const element = document.getElementById(field);
                if (element) {
                    if (element.tagName === 'SELECT') element.disabled = !editing;
                    else element.readOnly = !editing;
                }
            });
            actions.hidden = !editing;
            editButton.hidden = editing;
        };
        editButton.addEventListener('click', () => {
            originalValues = profileValues(form);
            setEditing(true);
            document.getElementById('firstName').focus();
        });
        cancelButton.addEventListener('click', () => {
            restoreProfileValues(form, originalValues);
            setEditing(false);
        });
        form.addEventListener('submit', async (event) => {
            event.preventDefault();
            saveButton.disabled = true;
            try {
                const payload = Object.fromEntries(new FormData(form).entries());
                await fetchJson('/api/patient/profile', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                    body: JSON.stringify(payload),
                });
                originalValues = profileValues(form);
                setEditing(false);
                showNotice('Your profile has been updated.', 'success');
            } catch (error) {
                showNotice(error.message || 'Unable to save profile.', 'danger');
            } finally {
                saveButton.disabled = false;
            }
        });

        document.getElementById('deactivatePatientAccount').addEventListener('click', async () => {
            const ok = await MediSlotDialog.confirm({
              title: 'Deactivate your account?',
              message: 'You will be signed out and will not be able to sign in again. Upcoming appointments are not cancelled automatically.',
              confirmLabel: 'Deactivate',
              cancelLabel: 'Keep my account',
              tone: 'danger',
            });
            if (!ok) return;
            await fetchJson('/api/patient/profile', { method: 'DELETE' });
            window.location.assign('/login');
        });
    } catch (error) {
        showNotice(error.message || 'Unable to load profile.', 'danger');
    }
}

function profileFields() {
    return ['firstName', 'lastName', 'phoneNumber', 'dateOfBirth', 'gender',
        'emergencyContactName', 'emergencyContactPhone'];
}

function profileValues(form) {
    return Object.fromEntries(profileFields().map(id => [id, document.getElementById(id).value]));
}

function restoreProfileValues(form, values) {
    Object.entries(values).forEach(([id, value]) => {
        document.getElementById(id).value = value;
    });
}
let currentWeekFrom = null;
let currentWeekDayCount = 0;

document.addEventListener('DOMContentLoaded', () => {
  const screen = document.querySelector('[data-patient-page]');
  if (!screen) return;


  const page = screen.dataset.patientPage;
  if (page === 'dashboard') loadDashboard();
  else {
    myBookingsReady = loadPatientIdentity();
    if (page !== 'waitlists') refreshOfferBadge();
  }

  if (page === 'profile') initializePatientProfile();
  if (page === 'doctors') initializeDoctorSearch();
  if (page === 'doctor-profile') {
    initializeDoctorProfile(screen.dataset.doctorId);
    if (activeBookingRequestId || readPendingBooking()) resumePendingBooking();
  }
  if (page === 'appointments') {
    document.getElementById('refreshAppointments').addEventListener('click', loadAppointments);
    initializeAppointmentFilters();
    loadAppointments().then(() => {
      const wanted = new URLSearchParams(window.location.search).get('reschedule');
      if (!wanted) return;
      history.replaceState(null, '', window.location.pathname);
      const appointment = patientAppointments.find(item => item.id === wanted);
      if (appointment && canReschedule(appointment)) openRescheduleDialog(appointment);
    });
  }
  if (page === 'payments') initializePatientPayments();
  if (page === 'waitlists') initializeWaitlists();
});

let myBookingKeys = new Set();
let myBookingsReady = Promise.resolve();

function slotKeyFor(consultationTypeId, startValue) {
  const epoch = Math.floor(new Date(normalizeDateTime(startValue)).getTime() / 1000);
  return `${consultationTypeId}#${epoch}`;
}

async function loadPatientIdentity() {
  try {
    const data = await fetchJson('/api/patient/dashboard');
    setPatientName(data.patient?.full_name);
    myBookingKeys = new Set((data.appointments || [])
      .filter(item => item.status === 'CONFIRMED' || item.status === 'PENDING')
      .map(item => slotKeyFor(item.consultation_type_id, item.slot_start_utc)));
  } catch (error) {
    showNotice(error.message || 'Could not load your profile.', 'danger');
  }
}

async function loadDashboard() {
  const loading = document.getElementById('dashboardAppointmentsLoading');
  const error = document.getElementById('dashboardAppointmentsError');
  const empty = document.getElementById('dashboardAppointmentsEmpty');
  const list = document.getElementById('dashboardAppointments');
  loading.hidden = false;
  error.hidden = true;
  empty.hidden = true;
  list.hidden = true;
  list.innerHTML = '';
  document.getElementById('patientDashboardDate').textContent = new Date().toLocaleDateString(undefined, {
    weekday: 'long', month: 'long', day: 'numeric',
  });

  refreshOfferBadge().then(offers => {
    if (!offers.length) return;
    const soonest = offers.reduce((a, b) => (Number(a.expires_at) < Number(b.expires_at) ? a : b));
    const minutes = Math.max(1, Math.round((Number(soonest.expires_at) * 1000 - Date.now()) / 60000));
    document.getElementById('dashboardOfferText').textContent =
      `${formatVisitTime(soonest.slot_start)} · accept within about ${minutes} min`;
    document.getElementById('dashboardOfferCallout').hidden = false;
  });

  try {
    const data = await fetchJson('/api/patient/dashboard');
    const name = data.patient?.full_name;
    setPatientName(name);
    const hour = new Date().getHours();
    const greeting = hour < 12 ? 'Good morning' : hour < 17 ? 'Good afternoon' : 'Good evening';
    document.getElementById('patientDashboardGreeting').textContent =
      name ? `${greeting}, ${name.split(/\s+/)[0]}` : greeting;

    const appointments = data.appointments || [];
    const upcoming = appointments.filter(item =>
      item.status === 'CONFIRMED' && new Date(normalizeDateTime(item.slot_start_utc)) >= new Date()
    ).sort((a, b) => new Date(normalizeDateTime(a.slot_start_utc)) - new Date(normalizeDateTime(b.slot_start_utc)));
    const completed = appointments.filter(item => item.status === 'COMPLETED').length;
    document.getElementById('upcomingCount').textContent = upcoming.length;
    document.getElementById('completedCount').textContent =
      completed ? `${completed} completed so far` : 'Confirmed and ahead of you';

    const next = upcoming[0];
    const nextCard = document.getElementById('nextAppointmentContent');
    if (next) {
      nextCard.innerHTML = `
        <strong>${escapeHtml(formatVisitTime(next.slot_start_utc))}</strong>
        <span class="next-visit-doctor">${MediSlotAvatar.html(next.doctor_name, next.doctor_photo_url, 'doctor-avatar-sm')}
          <span>${escapeHtml(next.doctor_name || 'Doctor')} · ${escapeHtml(next.consultation_type || 'Consultation')}<small>${escapeHtml(next.hospital_name || '')}</small></span>
        </span>`;
      const details = document.createElement('button');
      details.type = 'button';
      details.className = 'btn btn-secondary btn-sm';
      details.textContent = 'View details';
      details.addEventListener('click', () => showAppointmentDetails(next));
      nextCard.appendChild(details);
    } else {
      nextCard.innerHTML = '<strong>No visit booked</strong><span>When you book, it will show here.</span>';
    }

    if (!upcoming.length) {
      empty.hidden = false;
      return;
    }
    upcoming.slice(1, 6).forEach(appointment => list.appendChild(createAppointmentItem(appointment)));
    list.hidden = upcoming.length < 2;
    if (upcoming.length < 2) {
      empty.hidden = false;
      empty.querySelector('.empty-title').textContent = 'Nothing else booked';
      empty.querySelector('.empty-desc').textContent = 'Your next visit is shown above.';
    }
  } catch (errorValue) {
    error.textContent = errorValue.message || 'Could not load your dashboard.';
    error.hidden = false;
  } finally {
    loading.hidden = true;
  }
}

/* "Tue, 4 Dec · 11:00 AM" — compact, and the user's own timezone. */
function formatVisitTime(value) {
  const date = new Date(normalizeDateTime(value));
  if (Number.isNaN(date.getTime())) return String(value || '');
  const day = date.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
  const time = date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  return `${day} · ${time}`;
}

function initializeDoctorSearch() {
  document.getElementById('doctorSearchForm').addEventListener('submit', event => {
    event.preventDefault();
    doctorPage = 1;
    loadDoctors();
  });
  document.getElementById('previousDoctors').addEventListener('click', () => {
    if (doctorPage > 1) {
      doctorPage--;
      loadDoctors();
    }
  });
  document.getElementById('nextDoctors').addEventListener('click', () => {
    if (doctorPage * DOCTORS_PER_PAGE < doctorTotal) {
      doctorPage++;
      loadDoctors();
    }
  });
  loadDoctorSearchOptions()
    .catch(error => {
      const optionsError = document.getElementById('doctorSearchOptionsError');
      optionsError.textContent = error.message || 'Could not load search filters.';
      optionsError.hidden = false;
    })
    .finally(loadDoctors);
}

async function loadDoctorSearchOptions() {
  const data = await fetchJson('/api/patient/doctors/search-options');
  const specialization = document.getElementById('specializationInput');
  const hospital = document.getElementById('hospitalInput');
  const city = document.getElementById('cityInput');

  (data.specializations || []).forEach(name => {
    specialization.add(new Option(name, name));
  });
  (data.hospitals || []).forEach(item => {
    hospital.add(new Option(
      item.city ? `${item.name} · ${item.city}` : item.name,
      item.hospital_id,
    ));
  });
  (data.cities || []).forEach(name => city.add(new Option(name, name)));
}

async function loadDoctors() {
  const loading = document.getElementById('doctorSearchLoading');
  const results = document.getElementById('doctorResults');
  const empty = document.getElementById('doctorEmptyState');
  const error = document.getElementById('doctorSearchError');
  loading.hidden = false;
  error.hidden = true;
  empty.hidden = true;
  results.innerHTML = '';
  document.getElementById('doctorPagination').hidden = true;

  const params = new URLSearchParams({
    search: document.getElementById('doctorSearchInput').value.trim(),
    specialization: document.getElementById('specializationInput').value.trim(),
    hospital: document.getElementById('hospitalInput').value.trim(),
    city: document.getElementById('cityInput').value.trim(),
    page: String(doctorPage),
    limit: String(DOCTORS_PER_PAGE),
  });

  try {
    const data = await fetchJson(`/api/patient/doctors?${params}`);
    const doctors = data.doctors || [];
    doctorTotal = Number(data.total || 0);
    document.getElementById('doctorResultCount').textContent = doctorTotal
      ? `${doctorTotal} found` : '';
    if (!doctors.length) {
      empty.hidden = false;
      return;
    }

    doctors.forEach(doctor => results.appendChild(createDoctorCard(doctor)));
    const pageCount = Math.max(1, Math.ceil(doctorTotal / DOCTORS_PER_PAGE));
    document.getElementById('doctorPageLabel').textContent = `Page ${doctorPage} of ${pageCount}`;
    document.getElementById('previousDoctors').disabled = doctorPage <= 1;
    document.getElementById('nextDoctors').disabled = doctorPage >= pageCount;
    document.getElementById('doctorPagination').hidden = pageCount <= 1;
  } catch (errorValue) {
    error.textContent = errorValue.message || 'Could not load doctors.';
    error.hidden = false;
  } finally {
    loading.hidden = true;
  }
}

function createDoctorCard(doctor) {
  const card = document.createElement('article');
  card.className = 'doctor-result';
  card.innerHTML = `
    ${MediSlotAvatar.html(doctor.doctor_name, doctor.photo_url)}
    <div class="doctor-result-info">
      <h3>${escapeHtml(doctor.doctor_name || 'Doctor')}</h3>
      <p class="doctor-specialty">${escapeHtml(doctor.specializations || 'General practice')}</p>
      <p>${escapeHtml(doctor.hospital_name || 'Hospital')}${doctor.city ? `, ${escapeHtml(doctor.city)}` : ''}</p>
      <p>${Number(doctor.experience_years || 0)} years experience</p>
    </div>
    <div class="doctor-result-action">
      <span>${doctor.starting_fee == null ? 'Fees vary' : `From ${MediSlotMoney.formatINR(doctor.starting_fee, 0)}`}</span>
      <a class="btn btn-primary btn-sm" href="/patient/doctors/${encodeURIComponent(doctor.doctor_id)}">Book</a>
    </div>`;
  return card;
}

function initializeDoctorProfile(doctorId) {
  availabilityStart = toDateInputValue(new Date());
  document.getElementById('consultationSelect').addEventListener('change', event => {
    selectedConsultation = event.target.value || null;
    loadDoctorSlots();
  });
  document.getElementById('onlyFreeSeats').addEventListener('change', renderDoctorSlots);
  document.getElementById('previousAvailabilityWeek').addEventListener('click', () => {
    if (availabilityWeek > 0) {
      availabilityWeek--;
      loadDoctorSlots();
    }
  });
  document.getElementById('nextAvailabilityWeek').addEventListener('click', () => {
    if ((availabilityWeek + 1) * 7 < AVAILABILITY_WINDOW_DAYS) {
      availabilityWeek++;
      loadDoctorSlots();
    }
  });
  document.getElementById('bookAppointmentButton').addEventListener('click', bookAppointment);
  loadDoctorProfile(doctorId);
}

async function loadDoctorProfile(doctorId) {
  const loading = document.getElementById('doctorProfileLoading');
  const content = document.getElementById('doctorProfileContent');
  const error = document.getElementById('doctorProfileError');
  loading.hidden = false;
  error.hidden = true;
  content.innerHTML = '';
  try {
    const data = await fetchJson(`/api/patient/doctors/${encodeURIComponent(doctorId)}`);
    selectedDoctor = data.doctor;
    availabilityStart = dateKeyInTimezone(
      new Date().toISOString(),
      selectedDoctor.timezone || 'UTC',
    );
    renderDoctorProfile(selectedDoctor);
    const selector = document.getElementById('consultationSelect');
    (selectedDoctor.consultations || []).forEach(consultation => {
      selector.add(new Option(
        `${consultation.name} · ${consultation.duration_minutes} min · ${MediSlotMoney.formatINR(consultation.fee)}`,
        consultation.consultation_type_id,
      ));
    });
    if (selector.options.length > 1) {
      selectedConsultation = selector.value || null;
      await loadDoctorSlots();
    } else {
      error.textContent = 'This doctor has no active consultation types available.';
      error.hidden = false;
    }
  } catch (errorValue) {
    error.textContent = errorValue.message || 'Could not load doctor profile.';
    error.hidden = false;
  } finally {
    loading.hidden = true;
  }
}

function renderDoctorProfile(doctor) {
  const profile = document.getElementById('doctorProfileContent');
  document.title = `${doctor.doctor_name || 'Doctor'} | MediSlot`;
  profile.innerHTML = MediSlotDoctorHero.html({
    name: doctor.doctor_name,
    photoUrl: doctor.photo_url,
    specialties: String(doctor.specializations || '').split(',').map(item => item.trim()).filter(Boolean),
    verified: true,
    experienceYears: Number(doctor.experience_years || 0),
    qualification: doctor.qualification,
    languages: Array.isArray(doctor.languages) ? doctor.languages : [],
    clinic: doctor.hospital_name,
    address: doctor.hospital_address,
    clinicPhone: doctor.hospital_phone,
    visits: (doctor.consultations || []).map(item => ({
      id: item.consultation_type_id, name: item.name, minutes: item.duration_minutes, fee: item.fee,
    })),
  }, { selectableVisits: true });
  // Picking a visit type in the card filters the times below.
  profile.querySelectorAll('[data-visit-id]').forEach(button => button.addEventListener('click', () => {
    const select = document.getElementById('consultationSelect');
    select.value = select.value === button.dataset.visitId ? '' : button.dataset.visitId;
    select.dispatchEvent(new Event('change'));
    profile.querySelectorAll('[data-visit-id]').forEach(item =>
      item.classList.toggle('selected', item.dataset.visitId === select.value));
    document.getElementById('bookingTitle').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }));
}

async function loadDoctorSlots() {
  const loading = document.getElementById('slotLoading');
  const empty = document.getElementById('slotEmptyState');
  const error = document.getElementById('slotError');
  error.hidden = true;
  empty.hidden = true;
  selectedSlot = null;
  updateBookingButton();
  if (!selectedDoctor) return;

  loading.hidden = false;
  const firstOffset = availabilityWeek * 7;
  const dayCount = Math.min(7, AVAILABILITY_WINDOW_DAYS - firstOffset);
  const from = addCalendarDays(availabilityStart, firstOffset);
  const to = addCalendarDays(from, dayCount - 1);
  const weekStartDate = new Date(`${from}T12:00:00`);
  const weekEndDate = new Date(`${to}T12:00:00`);
  document.getElementById('availabilityWeekLabel').textContent =
    new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric' })
      .formatRange(weekStartDate, weekEndDate);
  document.getElementById('previousAvailabilityWeek').disabled = availabilityWeek === 0;
  document.getElementById('nextAvailabilityWeek').disabled =
    firstOffset + dayCount >= AVAILABILITY_WINDOW_DAYS;
  const params = new URLSearchParams({
    doctor_id: selectedDoctor.doctor_id,
    from,
    to,
    include_full: 'true',
  });
  if (selectedConsultation) params.set('consultation_type_id', selectedConsultation);
  try {
    const data = await fetchJson(`/api/slots?${params}`);
    document.getElementById('slotTimezone').textContent = data.timezone
      ? `Times shown in ${data.timezone}` : '';
    selectedDoctor.timezone = data.timezone || selectedDoctor.timezone;
    currentWeekSlots = data.slots || [];
    currentWeekFrom = from;
    currentWeekDayCount = dayCount;
    await myBookingsReady;
    renderDoctorSlots();
  } catch (errorValue) {
    error.textContent = errorValue.message || 'Could not load available times.';
    error.hidden = false;
  } finally {
    loading.hidden = true;
  }
}

function renderDoctorSlots() {
  const results = document.getElementById('slotResults');
  const empty = document.getElementById('slotEmptyState');
  const slots = currentWeekSlots;
  const from = currentWeekFrom;
  const dayCount = currentWeekDayCount;
  if (!from) return;
  const onlyFreeSeats = document.getElementById('onlyFreeSeats').checked;
  const visibleSlots = slots.filter(slot =>
    !selectedConsultation || slot.consultation_type_id === selectedConsultation
  ).filter(slot => !onlyFreeSeats || Number(slot.free_seats) > 0 || myBookingKeys.has(slot.slot_id));
  results.replaceChildren();

  const openSlots = slots.filter(slot => Number(slot.free_seats) > 0);
  document.getElementById('openSlotCount').textContent =
    `${openSlots.length} open ${openSlots.length === 1 ? 'slot' : 'slots'}`;
  document.getElementById('freeSeatCount').textContent =
    `${openSlots.reduce((total, slot) => total + Number(slot.free_seats || 0), 0)} free seats`;
  empty.hidden = visibleSlots.length > 0;
  if (!visibleSlots.length) return;

  for (let dayOffset = 0; dayOffset < dayCount; dayOffset++) {
    const dateKey = addCalendarDays(from, dayOffset);
    const daySlots = visibleSlots.filter(slot =>
      dateKeyInTimezone(slot.start_time, selectedDoctor.timezone || 'UTC') === dateKey
    ).sort((left, right) => left.start_time.localeCompare(right.start_time));
    if (!daySlots.length) continue;

    const group = document.createElement('section');
    group.className = 'patient-slot-day';
    const heading = document.createElement('div');
    heading.className = 'patient-slot-day-heading';
    const title = document.createElement('h3');
    title.textContent = new Intl.DateTimeFormat(undefined, {
      weekday: 'long', month: 'short', day: 'numeric',
    }).format(new Date(`${dateKey}T12:00:00`));
    const seats = document.createElement('span');
    const totalFree = daySlots.reduce((total, slot) => total + Number(slot.free_seats || 0), 0);
    seats.textContent = `${totalFree} free ${totalFree === 1 ? 'seat' : 'seats'}`;
    heading.append(title, seats);

    const cards = document.createElement('div');
    cards.className = 'patient-slot-cards';
    daySlots.forEach(slot => cards.appendChild(createPatientSlotCard(slot)));
    group.append(heading, cards);
    results.appendChild(group);
  }
}

function createPatientSlotCard(slot) {
  const wrapper = document.createElement('article');
  wrapper.className = 'patient-slot-card';
  const mine = myBookingKeys.has(slot.slot_id);
  const select = document.createElement('button');
  select.type = 'button';
  select.className = `patient-slot-select${mine ? ' mine' : Number(slot.free_seats) > 0 ? '' : ' full'}`;
  select.disabled = mine || Number(slot.free_seats) <= 0;
  select.setAttribute('aria-pressed', 'false');
  const consultation = (selectedDoctor.consultations || []).find(item =>
    item.consultation_type_id === slot.consultation_type_id
  );
  const name = document.createElement('strong');
  name.textContent = formatSlotTime(slot.start_time, selectedDoctor.timezone);
  const details = document.createElement('span');
  const fee = Number(consultation?.fee || 0);
  details.textContent = `${consultation?.name || 'Consultation'} · ${fee > 0 ? MediSlotMoney.formatINR(fee, 0) : 'Free'}`;
  const seats = document.createElement('small');
  if (mine) seats.textContent = 'Your booking';
  else if (Number(slot.free_seats) <= 0) seats.textContent = 'Full';
  else if (Number(slot.capacity || 1) > 1) seats.textContent = `${slot.free_seats} of ${slot.capacity} seats left`;
  select.append(name, details);
  if (seats.textContent) select.append(seats);
  select.addEventListener('click', () => {
    selectedSlot = slot;
    document.querySelectorAll('.patient-slot-select').forEach(button => {
      const selected = button === select;
      button.classList.toggle('selected', selected);
      button.setAttribute('aria-pressed', String(selected));
    });
    updateBookingButton();
  });
  wrapper.appendChild(select);

  if (!mine && Number(slot.free_seats) <= 0) {
    const waitlistButton = document.createElement('button');
    waitlistButton.type = 'button';
    waitlistButton.className = 'btn btn-secondary btn-sm';
    waitlistButton.textContent = 'Join waitlist';
    waitlistButton.setAttribute('aria-label', `Join the waitlist for ${formatSlotTime(slot.start_time, selectedDoctor.timezone)}`);
    waitlistButton.addEventListener('click', () => joinWaitlist(slot, waitlistButton));
    wrapper.appendChild(waitlistButton);
  }
  return wrapper;
}

async function bookAppointment() {
  if (!selectedDoctor || !selectedSlot) return;
  const button = document.getElementById('bookAppointmentButton');
  if (activeBookingRequestId) return;
  const bookingPayload = {
    consultation_type_id: selectedSlot.consultation_type_id,
    appointment_datetime: selectedSlot.start_time,
  };
  const previousRequest = readPendingBooking();
  if (previousRequest && !sameBookingPayload(previousRequest, bookingPayload)) return;
  const pendingRequest = {
    ...(previousRequest || {}),
    idempotencyKey: previousRequest?.idempotencyKey || createIdempotencyKey(),
    ...bookingPayload,
  };
  savePendingBooking(pendingRequest);
  button.disabled = true;
  button.textContent = 'Requesting...';
  try {
    const request = await fetchJson('/api/patient/book-appointment', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Idempotency-Key': pendingRequest.idempotencyKey,
      },
      body: JSON.stringify(bookingPayload),
    });
    if (request.status === 'PENDING' && request.request_id) {
      activeBookingRequestId = request.request_id;
      savePendingBooking({ ...pendingRequest, requestId: activeBookingRequestId });
    }
    let booking = request;
    if (request.status === 'PENDING' && request.request_id) {
      showNotice('Your booking request is queued. Checking its status…', 'info');
      booking = await waitForBookingResult(request.request_id);
    }
    if (booking.status === 'PENDING') {
      showNotice(
        `Booking request ${activeBookingRequestId} is still processing. Do not submit another request.`,
        'info',
      );
      selectedSlot = null;
      return;
    }
    clearPendingBooking();
    if (booking.status === 'DECLINED') {
      throw new Error(booking.message || 'The booking request was declined.');
    }
    if (booking.status !== 'CONFIRMED') {
      showNotice('Your booking is still processing. You can check its status in a moment.', 'info');
      return;
    }
    const bookedConsultation = (selectedDoctor.consultations || []).find(item =>
      item.consultation_type_id === selectedSlot.consultation_type_id
    );
    const paid = Number(bookedConsultation?.fee || 0);
    showNotice(
      `Booked for ${formatVisitTime(selectedSlot.start_time)}.${paid > 0 ? ` ${MediSlotMoney.formatINR(paid, 0)} paid.` : ''}`,
      'success',
    );
    myBookingKeys.add(selectedSlot.slot_id);
    selectedSlot = null;
    await loadDoctorSlots();
  } catch (error) {
    if (error.data?.status === 'DECLINED') {
      clearPendingBooking();
    }
    showNotice(error.message || 'Could not book this appointment.', 'danger');
    await loadDoctorSlots();
  } finally {
    button.textContent = 'Book appointment';
    updateBookingButton();
  }
}

function createIdempotencyKey() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  }
  return `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

async function waitForBookingResult(requestId) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    await new Promise(resolve => setTimeout(resolve, 1000));
    const response = await fetchJson(
      `/api/patient/booking-requests/${encodeURIComponent(requestId)}`,
    );
    const booking = response.booking_request || {};
    if (booking.status === 'CONFIRMED' || booking.status === 'DECLINED') {
      return {
        ...booking,
        message: booking.result_message || booking.message,
      };
    }
  }
  return { status: 'PENDING', request_id: requestId };
}

async function resumePendingBooking() {
  try {
    let requestId = activeBookingRequestId;
    let result;
    if (!requestId) {
      const pendingRequest = readPendingBooking();
      if (!pendingRequest) return;
      const request = await fetchJson('/api/patient/book-appointment', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': pendingRequest.idempotencyKey,
        },
        body: JSON.stringify({
          consultation_type_id: pendingRequest.consultation_type_id,
          appointment_datetime: pendingRequest.appointment_datetime,
        }),
      });
      if (request.status === 'CONFIRMED' || request.status === 'DECLINED') {
        requestId = request.request_id;
        result = request;
      } else if (request.request_id) {
        requestId = request.request_id;
        activeBookingRequestId = requestId;
        savePendingBooking({ ...pendingRequest, requestId });
        result = await waitForBookingResult(requestId);
      } else {
        result = { status: 'PENDING', request_id: requestId };
      }
    } else {
      result = await waitForBookingResult(requestId);
    }
    if (result.status === 'PENDING') {
      showNotice(
        `Booking request ${requestId || 'with an uncertain response'} is still processing. Do not submit another request.`,
        'info',
      );
      return;
    }
    clearPendingBooking();
    if (result.status === 'CONFIRMED') {
      showNotice(`Booking request ${requestId} is confirmed.`, 'success');
    } else {
      showNotice(result.message || 'The booking request was declined.', 'danger');
    }
  } catch (error) {
    if (error.data?.status === 'DECLINED') {
      clearPendingBooking();
    }
    showNotice(error.message || 'Could not check the booking request status.', 'danger');
  }
}

function readPendingBooking() {
  const stored = sessionStorage.getItem(PENDING_BOOKING_STORAGE_KEY);
  if (!stored) return null;
  let pending;
  try {
    pending = JSON.parse(stored);
  } catch {
    sessionStorage.removeItem(PENDING_BOOKING_STORAGE_KEY);
    return null;
  }
  if (
    pending
    && typeof pending === 'object'
    && typeof pending.idempotencyKey === 'string'
    && typeof pending.consultation_type_id === 'string'
    && typeof pending.appointment_datetime === 'string'
  ) {
    return pending;
  }
  sessionStorage.removeItem(PENDING_BOOKING_STORAGE_KEY);
  return null;
}

function savePendingBooking(pending) {
  sessionStorage.setItem(PENDING_BOOKING_STORAGE_KEY, JSON.stringify(pending));
  if (pending.requestId) {
    sessionStorage.setItem('medislotPendingBookingRequest', pending.requestId);
  }
}

function clearPendingBooking() {
  activeBookingRequestId = null;
  sessionStorage.removeItem('medislotPendingBookingRequest');
  sessionStorage.removeItem(PENDING_BOOKING_STORAGE_KEY);
}

function sameBookingPayload(pending, payload) {
  return pending.consultation_type_id === payload.consultation_type_id
    && pending.appointment_datetime === payload.appointment_datetime;
}

function updateBookingButton() {
  const button = document.getElementById('bookAppointmentButton');
  if (!button) return;
  const pendingRequest = readPendingBooking();
  const selectedPayload = selectedSlot && {
    consultation_type_id: selectedSlot.consultation_type_id,
    appointment_datetime: selectedSlot.start_time,
  };
  const differentPendingRequest = pendingRequest && selectedPayload
    && !sameBookingPayload(pendingRequest, selectedPayload);
  const text = document.getElementById('bookingSelectionText');
  const title = document.getElementById('bookingSelectionTitle');
  button.disabled = !selectedSlot || Boolean(activeBookingRequestId) || Boolean(differentPendingRequest);
  if (title) {
    title.textContent = selectedSlot
      ? `${formatVisitTime(selectedSlot.start_time)}`
      : 'Choose a time';
  }
  if (text) {
    const consultation = selectedSlot && (selectedDoctor.consultations || []).find(item =>
      item.consultation_type_id === selectedSlot.consultation_type_id
    );
    text.textContent = selectedSlot
      ? [
          consultation?.name || 'Consultation',
          consultation?.duration_minutes ? `${consultation.duration_minutes} min` : '',
          Number(consultation?.fee || 0) > 0
            ? `${MediSlotMoney.formatINR(consultation.fee, 0)}, paid when you book`
            : 'Free',
        ].filter(Boolean).join(' · ')
      : 'Select an open time below.';
  }
}

function addCalendarDays(dateKey, days) {
  const date = new Date(`${dateKey}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString().slice(0, 10);
}

function dateKeyInTimezone(value, timezone) {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: timezone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date(normalizeDateTime(value)));
  const values = Object.fromEntries(parts.map(part => [part.type, part.value]));
  return `${values.year}-${values.month}-${values.day}`;
}

async function loadAppointments() {
  const loading = document.getElementById('patientAppointmentsLoading');
  const error = document.getElementById('patientAppointmentsError');
  const table = document.getElementById('patientAppointmentsContainer');
  const empty = document.getElementById('patientAppointmentsEmpty');
  const body = document.getElementById('patientAppointmentsBody');
  loading.hidden = false;
  error.hidden = true;
  table.hidden = true;
  empty.hidden = true;
  body.innerHTML = '';
  try {
    const data = await fetchJson('/api/patient/dashboard');
    setPatientName(data.patient?.full_name);
    patientAppointments = data.appointments || [];
    renderAppointments();
  } catch (errorValue) {
    error.textContent = errorValue.message || 'Could not load your appointments.';
    error.hidden = false;
  } finally {
    loading.hidden = true;
  }
}

let appointmentView = 'upcoming';

function initializeAppointmentFilters() {
  document.getElementById('appointmentSearch').addEventListener('input', renderAppointments);
  document.querySelectorAll('[data-appointment-view]').forEach(button => {
    button.addEventListener('click', () => {
      appointmentView = button.dataset.appointmentView;
      document.querySelectorAll('[data-appointment-view]').forEach(other => {
        const active = other === button;
        other.classList.toggle('active', active);
        other.setAttribute('aria-pressed', String(active));
      });
      renderAppointments();
    });
  });
}

function appointmentBucket(appointment) {
  const status = String(appointment.status || '');
  if (status.startsWith('CANCELLED')) return 'cancelled';
  const future = new Date(normalizeDateTime(appointment.slot_start_utc)) >= new Date();
  return status === 'CONFIRMED' && future ? 'upcoming' : 'past';
}


function renderAppointments() {
  const table = document.getElementById('patientAppointmentsContainer');
  const empty = document.getElementById('patientAppointmentsEmpty');
  const body = document.getElementById('patientAppointmentsBody');
  if (!table || !body) return;
  const query = document.getElementById('appointmentSearch').value.trim().toLowerCase();
  const counts = { upcoming: 0, past: 0, cancelled: 0 };
  patientAppointments.forEach(appointment => { counts[appointmentBucket(appointment)] += 1; });
  Object.entries(counts).forEach(([view, count]) => {
    const label = document.getElementById(`appointmentCount-${view}`);
    if (label) label.textContent = count ? ` ${count}` : '';
  });
  const time = item => new Date(normalizeDateTime(item.slot_start_utc)).getTime();
  const filtered = patientAppointments
    .filter(appointment => appointmentBucket(appointment) === appointmentView)
    .filter(appointment => !query || [
      appointment.doctor_name, appointment.hospital_name, appointment.consultation_type,
    ].join(' ').toLowerCase().includes(query))
    .sort((a, b) => (appointmentView === 'upcoming' ? time(a) - time(b) : time(b) - time(a)));
  body.replaceChildren(...filtered.map(createAppointmentRow));
  table.hidden = filtered.length === 0;
  empty.hidden = filtered.length > 0;
  empty.textContent = query
    ? 'No appointments match your search.'
    : { upcoming: 'No upcoming appointments.', past: 'No past visits yet.', cancelled: 'No cancelled appointments.' }[appointmentView];
}

function createAppointmentRow(appointment) {
  const row = document.createElement('tr');
  row.classList.add('patient-appointment-row');
  row.tabIndex = 0;
  row.setAttribute('aria-label', `Appointment with ${appointment.doctor_name || 'doctor'}, open details`);
  const open = event => {
    if (!event.target.closest('button')) showAppointmentDetails(appointment);
  };
  row.addEventListener('click', open);
  row.addEventListener('keydown', event => {
    if ((event.key === 'Enter' || event.key === ' ') && !event.target.closest('button')) {
      event.preventDefault();
      showAppointmentDetails(appointment);
    }
  });

  const when = document.createElement('td');
  when.dataset.label = 'When';
  when.innerHTML = `<strong>${escapeHtml(formatVisitTime(appointment.slot_start_utc))}</strong>`;
  const doctor = document.createElement('td');
  doctor.dataset.label = 'Doctor';
  doctor.innerHTML = `<span class="cell-with-avatar">${MediSlotAvatar.html(appointment.doctor_name, appointment.doctor_photo_url, 'doctor-avatar-sm')}
    <span>${escapeHtml(appointment.doctor_name || 'Doctor')}<small>${escapeHtml(appointment.hospital_name || '')}</small></span></span>`;
  const visit = document.createElement('td');
  visit.dataset.label = 'Visit';
  visit.textContent = appointment.consultation_type || 'Consultation';
  const status = document.createElement('td');
  status.dataset.label = 'Status';
  status.appendChild(MediSlotStatus.badge('APPOINTMENT', appointment.status));

  const actions = document.createElement('td');
  actions.dataset.label = 'Actions';
  if (appointment.status === 'CONFIRMED') {
    if (canReschedule(appointment)) {
      const reschedule = document.createElement('button');
      reschedule.type = 'button';
      reschedule.className = 'btn btn-secondary btn-sm';
      reschedule.textContent = 'Reschedule';
      reschedule.addEventListener('click', () => openRescheduleDialog(appointment));
      actions.appendChild(reschedule);
    }
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn btn-outline-danger btn-sm patient-cancel-appointment';
    cancel.textContent = 'Cancel';
    cancel.addEventListener('click', () => cancelAppointment(appointment));
    actions.appendChild(cancel);
  } else {
    const details = document.createElement('button');
    details.type = 'button';
    details.className = 'btn btn-secondary btn-sm';
    details.textContent = 'Details';
    details.addEventListener('click', () => showAppointmentDetails(appointment));
    actions.appendChild(details);
  }
  row.append(when, doctor, visit, status, actions);
  return row;
}

async function cancelAppointment(appointment) {
  let quote;
  try {
    quote = await fetchJson(`/api/patient/appointments/${encodeURIComponent(appointment.id)}/refund-preview`);
  } catch (error) {
    showNotice(error.message || 'Could not check the refund for this appointment.', 'danger');
    return;
  }
  const fee = Number(appointment.fee_amount || 0);
  const refund = Number(quote.refund_amount || 0);
  const tier = String(quote.refund_tier || '').replaceAll('_', ' ');
  const refundLine = fee <= 0
    ? 'This visit is free, so there is nothing to refund.'
    : `You get ${MediSlotMoney.formatINR(refund, 0)} back (${quote.refund_percent ?? 0}%${tier ? `, ${tier} before` : ''}), refunded to you.`;
  const ok = await MediSlotDialog.confirm({
    title: 'Cancel this appointment?',
    message: `${appointment.doctor_name || 'Your doctor'} · ${formatVisitTime(appointment.slot_start_utc)}. ${refundLine}`,
    confirmLabel: 'Cancel appointment',
    cancelLabel: 'Keep it',
    tone: 'danger',
  });
  if (!ok) return;
  try {
    const result = await fetchJson(`/api/patient/appointments/${encodeURIComponent(appointment.id)}/cancel`, { method: 'POST' });
    showNotice(Number(result.refund_amount || 0) > 0
      ? `Appointment cancelled. Refund of ${MediSlotMoney.formatINR(result.refund_amount, 0)} recorded.`
      : 'Appointment cancelled.', 'success');
    refreshCurrentPage();
  } catch (error) {
    showNotice(error.message || 'Could not cancel this appointment.', 'danger');
  }
}

/* Reload whatever list the current page shows after a change. */
function refreshCurrentPage() {
  const page = document.querySelector('[data-patient-page]')?.dataset.patientPage;
  if (page === 'appointments') loadAppointments();
  else if (page === 'dashboard') loadDashboard();
  else if (page === 'payments') loadPatientPayments();
}

function createAppointmentItem(appointment) {
  const item = document.createElement('article');
  item.className = 'patient-appointment-item';
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'patient-appointment-open';
  button.setAttribute('aria-label', `Appointment with ${appointment.doctor_name || 'doctor'}, open details`);
  button.innerHTML = `
    <span class="patient-appointment-date">${escapeHtml(formatVisitTime(appointment.slot_start_utc))}</span>
    ${MediSlotAvatar.html(appointment.doctor_name, appointment.doctor_photo_url, 'doctor-avatar-sm')}
    <span class="patient-appointment-details">
      <strong>${escapeHtml(appointment.doctor_name || 'Doctor')}</strong>
      <span>${escapeHtml(appointment.consultation_type || 'Consultation')} · ${escapeHtml(appointment.hospital_name || '')}</span>
    </span>
    ${MediSlotStatus.badgeHtml('APPOINTMENT', appointment.status)}`;
  button.addEventListener('click', () => showAppointmentDetails(appointment));
  item.appendChild(button);
  return item;
}

function showAppointmentDetails(appointment) {
  const fee = Number(appointment.fee_amount || 0);
  const refund = Number(appointment.refund_amount || 0);
  const actions = [];
  if (appointment.status === 'CONFIRMED' && new Date(normalizeDateTime(appointment.slot_start_utc)) > new Date()) {
    actions.push({ label: 'Cancel appointment', tone: 'danger', onClick: () => cancelAppointment(appointment) });
    if (canReschedule(appointment) && document.getElementById('rescheduleDialog')) {
      actions.push({ label: 'Reschedule', tone: 'secondary', onClick: () => openRescheduleDialog(appointment) });
    } else if (canReschedule(appointment)) {
      actions.push({ label: 'Reschedule', tone: 'secondary', onClick: () => window.location.assign(`/patient/appointments?reschedule=${encodeURIComponent(appointment.id)}`) });
    }
  }
  MediSlotDialog.details({
    title: appointment.doctor_name || 'Appointment',
    subtitle: formatVisitTime(appointment.slot_start_utc),
    avatarHtml: MediSlotAvatar.html(appointment.doctor_name, appointment.doctor_photo_url),
    rows: [
      ['Where', [appointment.hospital_name, appointment.hospital_city].filter(Boolean).join(', ')],
      ['Visit', appointment.consultation_type || 'Consultation'],
      ['Status', MediSlotStatus.badge('APPOINTMENT', appointment.status)],
      ['Fee', fee > 0 ? `${MediSlotMoney.formatINR(fee, 0)} · ${MediSlotStatus.label('PAYMENT', appointment.payment_status || 'SUCCESS')}` : 'Free'],
      ['Refund', refund > 0 ? MediSlotMoney.formatINR(refund, 0) : ''],
      ['Rescheduled', Number(appointment.reschedule_count || 0) ? `${appointment.reschedule_count} of ${MAX_RESCHEDULES} times` : ''],
    ],
    note: '',
    actions,
  });
}

function initializePatientPayments() {
  ['paymentSearch', 'paymentStatusFilter'].forEach(id =>
    document.getElementById(id).addEventListener('input', renderPatientPayments)
  );
  document.getElementById('refreshPatientPayments').addEventListener('click', loadPatientPayments);
  loadPatientPayments();
}

let patientPaymentAppointments = [];

async function loadPatientPayments() {
  const loading = document.getElementById('patientPaymentsLoading');
  const error = document.getElementById('patientPaymentsError');
  const table = document.getElementById('patientPaymentsContainer');
  const empty = document.getElementById('patientPaymentsEmpty');
  loading.hidden = false;
  error.hidden = true;
  table.hidden = true;
  empty.hidden = true;
  try {
    const data = await fetchJson('/api/patient/dashboard');
    setPatientName(data.patient?.full_name);
    patientPaymentAppointments = (data.appointments || []).filter(appointment =>
      appointment.payment_status || Number(appointment.fee_amount || 0) > 0
    );
    renderPatientPayments();
  } catch (requestError) {
    error.textContent = requestError.message || 'Could not load payment history.';
    error.hidden = false;
  } finally {
    loading.hidden = true;
  }
}

function renderPatientPayments() {
  const body = document.getElementById('patientPaymentsBody');
  if (!body) return;
  const sum = list => list.reduce((total, item) => total + Number(item || 0), 0);
  const live = patientPaymentAppointments.filter(item => !String(item.status || '').startsWith('CANCELLED'));
  document.getElementById('paymentTotalVisits').textContent = String(live.filter(item => Number(item.fee_amount || 0) > 0).length);
  document.getElementById('paymentTotalPaid').textContent = MediSlotMoney.formatINR(
    sum(patientPaymentAppointments.filter(item => item.payment_status === 'SUCCESS').map(item => item.fee_amount)), 0);
  document.getElementById('paymentTotalRefunded').textContent = MediSlotMoney.formatINR(
    sum(patientPaymentAppointments.map(item => item.refund_amount)), 0);

  const query = document.getElementById('paymentSearch').value.trim().toLowerCase();
  const status = document.getElementById('paymentStatusFilter').value;
  const filtered = patientPaymentAppointments.filter(appointment => {
    const paymentStatus = String(appointment.payment_status || 'SUCCESS').toUpperCase();
    const searchable = [appointment.doctor_name, appointment.consultation_type].join(' ').toLowerCase();
    return (!query || searchable.includes(query)) && (!status || paymentStatus === status);
  }).sort((a, b) => new Date(normalizeDateTime(b.slot_start_utc)) - new Date(normalizeDateTime(a.slot_start_utc)));

  body.replaceChildren(...filtered.map(appointment => {
    const row = document.createElement('tr');
    row.className = 'patient-payment-row';
    row.tabIndex = 0;
    const cell = (label, content, className) => {
      const td = document.createElement('td');
      td.dataset.label = label;
      if (className) td.className = className;
      if (content instanceof Node) td.appendChild(content); else td.textContent = content;
      row.appendChild(td);
    };
    cell('Visit date', formatVisitTime(appointment.slot_start_utc));
    cell('Doctor', appointment.doctor_name || 'Doctor');
    cell('Visit', appointment.consultation_type || 'Consultation');
    cell('Amount', MediSlotMoney.formatINR(appointment.fee_amount || 0, 0), 'num');
    cell('Status', String(appointment.status || '').startsWith('CANCELLED')
      ? MediSlotStatus.badge('APPOINTMENT', appointment.status)
      : MediSlotStatus.badge('PAYMENT', appointment.payment_status || 'SUCCESS'));
    const details = document.createElement('button');
    details.type = 'button';
    details.className = 'btn btn-secondary btn-sm';
    details.textContent = 'Details';
    cell('', details);
    row.addEventListener('click', () => showPaymentDetails(appointment));
    row.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        showPaymentDetails(appointment);
      }
    });
    return row;
  }));
  document.getElementById('patientPaymentsContainer').hidden = filtered.length === 0;
  document.getElementById('patientPaymentsEmpty').hidden = filtered.length > 0;
}

function showPaymentDetails(appointment) {
  const refund = Number(appointment.refund_amount || 0);
  MediSlotDialog.details({
    title: 'Payment',
    subtitle: `${appointment.doctor_name || 'Doctor'} · ${formatVisitTime(appointment.slot_start_utc)}`,
    rows: [
      ['Visit', appointment.consultation_type || 'Consultation'],
      ['Where', [appointment.hospital_name, appointment.hospital_city].filter(Boolean).join(', ')],
      ['Amount', MediSlotMoney.formatINR(appointment.fee_amount || 0, 0)],
      ['Status', String(appointment.status || '').startsWith('CANCELLED')
        ? MediSlotStatus.badge('APPOINTMENT', appointment.status)
        : MediSlotStatus.badge('PAYMENT', appointment.payment_status || 'SUCCESS')],
      ['Paid', 'When you booked'],
      ['Refund', refund > 0 ? MediSlotMoney.formatINR(refund, 0) : ''],
    ],
    actions: [{ label: 'View appointment', tone: 'secondary', onClick: () => showAppointmentDetails(appointment) }],
  });
}

async function fetchJson(url, options = {}) {
  const response = await fetch(url, options);
  let data;
  try {
    data = await response.json();
  } catch (error) {
    data = {};
  }
  if (!response.ok) {
    const error = new Error(data.message || `Request failed (${response.status})`);
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

function setPatientName(name) {
  const label = name || 'Patient';
  const sidebarName = document.getElementById('sidebarPatientName');
  if (sidebarName) sidebarName.textContent = label;
  const initials = document.getElementById('sidebarPatientInitials');
  if (initials) initials.textContent = MediSlotText.initials(label);
}

/* Live seat offers expire in minutes, so every page shows the count. */
async function refreshOfferBadge() {
  const badge = document.getElementById('navOfferBadge');
  if (!badge) return [];
  try {
    const data = await fetchJson('/api/patient/waitlists');
    const live = (data.offers || []).filter(offer =>
      offer.status === 'OPEN' && Number(offer.expires_at) * 1000 > Date.now()
    );
    badge.textContent = String(live.length);
    badge.hidden = live.length === 0;
    return live;
  } catch (error) {
    return [];
  }
}

function showNotice(message, type) {
  const notice = document.getElementById('patientNotice');
  notice.className = `patient-notice patient-notice-${type}`;
  notice.textContent = message;
  notice.hidden = false;
  notice.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function toDateInputValue(value) {
  const year = value.getFullYear();
  const month = String(value.getMonth() + 1).padStart(2, '0');
  const day = String(value.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

function normalizeDateTime(value) {
  return MediSlotTime.normalize(value);
}

function formatDateTime(value) {
  return MediSlotTime.formatDateTime(value);
}

function formatSlotTime(value, timezone) {
  return MediSlotTime.formatTime(value, timezone);
}

function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}
/* ============================================================
   WAITLISTS
   ============================================================ */

async function joinWaitlist(slot, button) {
  button.disabled = true;
  try {
    const result = await fetchJson('/api/patient/waitlists', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ slot_id: slot.slot_id }),
    });
    button.textContent = 'On waitlist';
    showNotice(
      `${result.message || 'You joined the waitlist.'} We will email you if a seat opens, and you can accept it on the Waitlist page.`,
      'success',
    );
  } catch (error) {
    button.disabled = false;
    showNotice(error.message || 'Could not join the waitlist.', error.status === 409 ? 'warning' : 'danger');
  }
}

function initializeWaitlists() {
  document.getElementById('refreshWaitlists')?.addEventListener('click', loadWaitlists);
  loadWaitlists();
  // Offers are short-lived; keep the countdowns honest.
  window.setInterval(updateOfferCountdowns, 1000);
}

async function loadWaitlists() {
  const loading = document.getElementById('waitlistsLoading');
  const error = document.getElementById('waitlistsError');
  loading.hidden = false;
  error.hidden = true;
  try {
    const data = await fetchJson('/api/patient/waitlists');
    renderOffers(data.offers || []);
    renderWaitlistEntries(data.waitlists || []);
  } catch (err) {
    error.textContent = err.message || 'Could not load your waitlists.';
    error.hidden = false;
  } finally {
    loading.hidden = true;
  }
}

function renderOffers(offers) {
  const list = document.getElementById('offersList');
  const open = offers.filter(offer => offer.status === 'OPEN' && Number(offer.expires_at) * 1000 > Date.now());
  document.getElementById('offersSection').hidden = open.length === 0;
  list.replaceChildren(...open.map(offer => {
    const card = document.createElement('article');
    card.className = 'patient-offer-card';
    card.innerHTML = `
      <div>
        <strong>${escapeHtml(formatVisitTime(offer.slot_start))}</strong>
        <span class="patient-offer-countdown" data-expires-at="${Number(offer.expires_at)}"></span>
      </div>`;
    const accept = document.createElement('button');
    accept.type = 'button';
    accept.className = 'btn btn-primary';
    accept.textContent = 'Accept';
    accept.addEventListener('click', () => acceptOffer(offer, accept));
    card.appendChild(accept);
    const decline = document.createElement('button');
    decline.type = 'button';
    decline.className = 'btn btn-secondary';
    decline.textContent = 'Decline';
    decline.addEventListener('click', () => declineOffer(offer, decline));
    card.appendChild(decline);
    return card;
  }));
  updateOfferCountdowns();
}

function updateOfferCountdowns() {
  document.querySelectorAll('.patient-offer-countdown').forEach(label => {
    const seconds = Math.floor(Number(label.dataset.expiresAt) - Date.now() / 1000);
    if (seconds <= 0) {
      label.textContent = 'Expired';
      label.closest('.patient-offer-card')?.querySelectorAll('button').forEach(button => {
        button.disabled = true;
      });
      return;
    }
    const minutes = Math.floor(seconds / 60);
    label.textContent = `Expires in ${minutes}:${String(seconds % 60).padStart(2, '0')}`;
  });
}

async function acceptOffer(offer, button) {
  const buttons = button.closest('.patient-offer-card').querySelectorAll('button');
  buttons.forEach(action => { action.disabled = true; });
  try {
    await fetchJson(`/api/patient/waitlist-offers/${encodeURIComponent(offer.offer_id)}/accept`, { method: 'POST' });
    showNotice('Your appointment is confirmed. You can see it under Appointments.', 'success');
    loadWaitlists();
  } catch (error) {
    buttons.forEach(action => { action.disabled = false; });
    showNotice(error.message || 'Could not accept this offer.', 'danger');
    if (error.status === 409 || error.status === 404) loadWaitlists();
  }
}

async function declineOffer(offer, button) {
  const buttons = button.closest('.patient-offer-card').querySelectorAll('button');
  buttons.forEach(action => { action.disabled = true; });
  try {
    await fetchJson(`/api/patient/waitlist-offers/${encodeURIComponent(offer.offer_id)}/decline`, { method: 'POST' });
    showNotice('You declined the offer. If someone else is waiting, they may receive it next.', 'success');
    loadWaitlists();
  } catch (error) {
    buttons.forEach(action => { action.disabled = false; });
    showNotice(error.message || 'Could not decline this offer.', 'danger');
    if (error.status === 409 || error.status === 404) loadWaitlists();
  }
}

function renderWaitlistEntries(entries) {
  const body = document.getElementById('waitlistsBody');
  document.getElementById('waitlistsEmpty').hidden = entries.length > 0;
  document.getElementById('waitlistsTable').hidden = entries.length === 0;
  document.getElementById('waitlistCount').textContent = entries.length ? `${entries.length} of 5` : '';
  body.replaceChildren(...entries.map(entry => {
    const row = document.createElement('tr');
    const when = document.createElement('td');
    when.dataset.label = 'Slot';
    when.textContent = formatVisitTime(entry.slot_start);
    const joined = document.createElement('td');
    joined.dataset.label = 'Joined';
    joined.textContent = formatVisitTime(entry.joined_at);
    const actions = document.createElement('td');
    actions.dataset.label = 'Actions';
    const leave = document.createElement('button');
    leave.type = 'button';
    leave.className = 'btn btn-secondary btn-sm';
    leave.textContent = 'Leave';
    leave.addEventListener('click', async () => {
      const ok = await MediSlotDialog.confirm({
        title: 'Leave this waitlist?',
        message: `You will lose your place for ${formatVisitTime(entry.slot_start)}.`,
        confirmLabel: 'Leave waitlist',
        cancelLabel: 'Stay',
        tone: 'danger',
      });
      if (!ok) return;
      leave.disabled = true;
      try {
        await fetchJson('/api/patient/waitlists', {
          method: 'DELETE',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ slot_id: entry.slot_ref }),
        });
        loadWaitlists();
      } catch (error) {
        leave.disabled = false;
        showNotice(error.message || 'Could not leave the waitlist.', 'danger');
      }
    });
    actions.appendChild(leave);
    row.append(when, joined, actions);
    return row;
  }));
}

/* ============================================================
   RESCHEDULE
   ============================================================ */

let rescheduleAppointment = null;
let rescheduleSlot = null;

function canReschedule(appointment) {
  const start = new Date(normalizeDateTime(appointment.slot_start_utc)).getTime();
  return appointment.status === 'CONFIRMED'
    && Number(appointment.reschedule_count || 0) < MAX_RESCHEDULES
    && start - Date.now() > RESCHEDULE_CUTOFF_HOURS * 3600 * 1000
    && Boolean(appointment.doctor_id);
}

function openRescheduleDialog(appointment) {
  const dialog = document.getElementById('rescheduleDialog');
  if (!dialog) return;
  rescheduleAppointment = appointment;
  rescheduleSlot = null;
  document.getElementById('rescheduleCurrent').textContent =
    `${appointment.doctor_name || 'Doctor'} · ${formatVisitTime(appointment.slot_start_utc)}`;
  document.getElementById('rescheduleRemaining').textContent =
    `${MAX_RESCHEDULES - Number(appointment.reschedule_count || 0)} of ${MAX_RESCHEDULES} reschedules left`;
  document.getElementById('rescheduleError').hidden = true;
  document.getElementById('confirmReschedule').disabled = true;
  dialog.showModal();
  loadRescheduleSlots();
}

async function loadRescheduleSlots() {
  const list = document.getElementById('rescheduleSlots');
  list.innerHTML = '<div class="patient-loading"><span class="spinner"></span><span>Finding open times...</span></div>';
  const today = toDateInputValue(new Date());
  const params = new URLSearchParams({
    doctor_id: rescheduleAppointment.doctor_id,
    from: today,
    to: addCalendarDays(today, 27),
    consultation_type_id: rescheduleAppointment.consultation_type_id,
  });
  try {
    const data = await fetchJson(`/api/slots?${params}`);
    const current = new Date(normalizeDateTime(rescheduleAppointment.slot_start_utc)).getTime();
    const slots = (data.slots || []).filter(slot => {
      const start = new Date(normalizeDateTime(slot.start_time)).getTime();
      return slot.consultation_type_id === rescheduleAppointment.consultation_type_id
        && Number(slot.free_seats) > 0 && start !== current && start > Date.now() + 3600 * 1000;
    }).slice(0, 40);
    if (!slots.length) {
      list.innerHTML = '<div class="patient-empty">No other open times in the next four weeks.</div>';
      return;
    }
    list.replaceChildren(...slots.map(slot => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'patient-slot-select';
      button.setAttribute('aria-pressed', 'false');
      button.innerHTML = `<strong>${escapeHtml(formatVisitTime(slot.start_time))}</strong>
        <small>${Number(slot.free_seats)} ${Number(slot.free_seats) === 1 ? 'seat' : 'seats'} free</small>`;
      button.addEventListener('click', () => {
        rescheduleSlot = slot;
        list.querySelectorAll('.patient-slot-select').forEach(other => {
          other.classList.toggle('selected', other === button);
          other.setAttribute('aria-pressed', String(other === button));
        });
        document.getElementById('confirmReschedule').disabled = false;
      });
      return button;
    }));
  } catch (error) {
    list.innerHTML = '';
    const message = document.getElementById('rescheduleError');
    message.textContent = error.message || 'Could not load open times.';
    message.hidden = false;
  }
}

async function confirmReschedule() {
  if (!rescheduleAppointment || !rescheduleSlot) return;
  const button = document.getElementById('confirmReschedule');
  const message = document.getElementById('rescheduleError');
  const appointmentId = String(rescheduleAppointment.id);
  const consultationTypeId = String(rescheduleSlot.consultation_type_id);
  const appointmentDatetime = rescheduleSlot.start_time;
  const request = { appointmentId, consultationTypeId, appointmentDatetime };
  let pending;
  try {
    pending = JSON.parse(sessionStorage.getItem(PENDING_RESCHEDULE_STORAGE_KEY) || 'null');
  } catch {
    sessionStorage.removeItem(PENDING_RESCHEDULE_STORAGE_KEY);
  }
  if (pending && (
    typeof pending.key !== 'string'
    || !pending.appointmentId
    || !pending.consultationTypeId
    || !pending.appointmentDatetime
  )) {
    sessionStorage.removeItem(PENDING_RESCHEDULE_STORAGE_KEY);
    pending = null;
  }
  if (pending && (
    pending.appointmentId !== request.appointmentId
    || pending.consultationTypeId !== request.consultationTypeId
    || pending.appointmentDatetime !== request.appointmentDatetime
  )) {
    message.textContent = 'A previous reschedule is still being confirmed. Retry that same time before starting another reschedule.';
    message.hidden = false;
    return;
  }
  if (!pending) {
    pending = { ...request, key: createIdempotencyKey() };
    sessionStorage.setItem(PENDING_RESCHEDULE_STORAGE_KEY, JSON.stringify(pending));
  }
  button.disabled = true;
  button.textContent = 'Moving your appointment...';
  message.hidden = true;
  try {
    const started = await fetchJson(
      `/api/patient/appointments/${encodeURIComponent(appointmentId)}/reschedule`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': pending.key,
        },
        body: JSON.stringify({
          consultation_type_id: consultationTypeId,
          appointment_datetime: appointmentDatetime,
        }),
      },
    );
    pending.rescheduleId = started.reschedule_id;
    sessionStorage.setItem(PENDING_RESCHEDULE_STORAGE_KEY, JSON.stringify(pending));
    const result = await waitForReschedule(started.reschedule_id);
    if (result.status !== 'PENDING') {
      sessionStorage.removeItem(PENDING_RESCHEDULE_STORAGE_KEY);
    }
    document.getElementById('rescheduleDialog').close();
    if (result.status === 'SUCCEEDED') {
      showNotice(`Rescheduled to ${formatVisitTime(appointmentDatetime)}.`, 'success');
    } else {
      showNotice(result.message || 'That time could not be confirmed. Your original appointment is unchanged.', 'warning');
    }
    refreshCurrentPage();
  } catch (error) {
    message.textContent = error.message || 'Could not reschedule this appointment.';
    message.hidden = false;
  } finally {
    button.disabled = false;
    button.textContent = 'Confirm new time';
  }
}

async function resumePendingReschedule() {
  let pending;
  try {
    pending = JSON.parse(sessionStorage.getItem(PENDING_RESCHEDULE_STORAGE_KEY) || 'null');
  } catch {
    sessionStorage.removeItem(PENDING_RESCHEDULE_STORAGE_KEY);
    return;
  }
  if (!pending) return;
  if (
    typeof pending.key !== 'string'
    || !pending.appointmentId
    || !pending.consultationTypeId
    || !pending.appointmentDatetime
  ) {
    sessionStorage.removeItem(PENDING_RESCHEDULE_STORAGE_KEY);
    return;
  }

  try {
    const started = await fetchJson(
      `/api/patient/appointments/${encodeURIComponent(pending.appointmentId)}/reschedule`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Idempotency-Key': pending.key,
        },
        body: JSON.stringify({
          consultation_type_id: pending.consultationTypeId,
          appointment_datetime: pending.appointmentDatetime,
        }),
      },
    );
    pending.rescheduleId = started.reschedule_id;
    sessionStorage.setItem(PENDING_RESCHEDULE_STORAGE_KEY, JSON.stringify(pending));
    const result = await waitForReschedule(started.reschedule_id);
    if (result.status === 'PENDING') return;
    sessionStorage.removeItem(PENDING_RESCHEDULE_STORAGE_KEY);
    showNotice(
      result.status === 'SUCCEEDED'
        ? `Rescheduled to ${formatVisitTime(pending.appointmentDatetime)}.`
        : result.message || 'That time could not be confirmed. Your original appointment is unchanged.',
      result.status === 'SUCCEEDED' ? 'success' : 'warning',
    );
    refreshCurrentPage();
  } catch (error) {
    showNotice(error.message || 'Could not check the pending reschedule.', 'warning');
  }
}

async function waitForReschedule(rescheduleId) {
  for (let attempt = 0; attempt < 45; attempt += 1) {
    const status = await fetchJson(`/api/patient/reschedules/${encodeURIComponent(rescheduleId)}`);
    if (status.status !== 'PENDING') return status;
    await new Promise(resolve => window.setTimeout(resolve, 2000));
  }
  return { status: 'PENDING', message: 'This is taking longer than usual. Refresh in a minute to see the result.' };
}

document.addEventListener('DOMContentLoaded', () => {
  void resumePendingReschedule();
  const dialog = document.getElementById('rescheduleDialog');
  if (!dialog) return;
  document.getElementById('confirmReschedule').addEventListener('click', confirmReschedule);
  dialog.querySelectorAll('[data-close-reschedule]').forEach(button =>
    button.addEventListener('click', () => dialog.close())
  );
});
