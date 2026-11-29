window.MediSlotTime = {
  normalize(value) {
    const text = String(value || '').replace(' ', 'T');
    return /(?:Z|[+-]\d{2}:?\d{2})$/i.test(text) ? text : `${text}Z`;
  },

  formatDateTime(value, timeZone) {
    if (!value) return 'Time unavailable';
    const date = new Date(this.normalize(value));
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString(undefined, timeZone ? { timeZone } : undefined);
  },

  formatTime(value, timeZone) {
    if (!value) return 'Time unavailable';
    const date = new Date(this.normalize(value));
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleTimeString(undefined, {
      timeZone: timeZone || undefined,
      hour: 'numeric',
      minute: '2-digit',
    });
  },

  formatScheduleTime(value, timeZone) {
    if (!value) return '--:--';
    try {
      const date = new Date(this.normalize(value));
      if (Number.isNaN(date.getTime())) return String(value).substring(11, 16);
      return date.toLocaleTimeString([], {
        timeZone: timeZone || undefined,
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      });
    } catch (error) {
      return String(value).substring(11, 16);
    }
  },

  /* "Tue, Dec 2 · 10:00 AM" in the given timezone. */
  formatShort(value, timeZone) {
    if (!value) return '—';
    const date = new Date(this.normalize(value));
    if (Number.isNaN(date.getTime())) return String(value);
    const options = timeZone ? { timeZone } : {};
    const day = date.toLocaleDateString(undefined, { ...options, weekday: 'short', month: 'short', day: 'numeric' });
    const time = date.toLocaleTimeString(undefined, { ...options, hour: 'numeric', minute: '2-digit' });
    return `${day} · ${time}`;
  },

  formatAppointmentTime(value, timeZone) {
    if (!value) return 'TBD';
    const date = new Date(this.normalize(value));
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString(undefined, {
      timeZone: timeZone || 'UTC',
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  },
};

window.MediSlotMoney = {
  round(value, fractionDigits = 2) {
    const amount = Number(value);
    const safeAmount = Number.isFinite(amount) ? amount : 0;
    return safeAmount.toFixed(fractionDigits);
  },

  formatINR(value, fractionDigits = 2) {
    return `₹${this.round(value, fractionDigits)}`;
  },
};

document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('.flash-container .alert').forEach(alert => {
    let dismissTimer;
    const dismiss = () => {
      alert.classList.add('is-dismissing');
      window.setTimeout(() => alert.remove(), 200);
    };
    alert.querySelector('.alert-close')?.addEventListener('click', dismiss);
    // Errors stay until dismissed; everything else fades after a few seconds.
    if (alert.classList.contains('alert-danger')) return;
    const startTimer = () => {
      window.clearTimeout(dismissTimer);
      dismissTimer = window.setTimeout(dismiss, 6000);
    };
    const stopTimer = () => window.clearTimeout(dismissTimer);
    alert.addEventListener('mouseenter', stopTimer);
    alert.addEventListener('mouseleave', startTimer);
    alert.addEventListener('focusin', stopTimer);
    alert.addEventListener('focusout', startTimer);
    startTimer();
  });

  document.querySelectorAll('.nav-item[aria-current="page"]').forEach(link => {
    link.setAttribute('aria-current', 'page');
  });
});

window.MediSlotNotifications = {
  LABELS: {
    AppointmentBooked: 'Booking confirmed',
    AppointmentCancelledByPatient: 'Cancelled by patient',
    AppointmentCancelledByDoctor: 'Cancelled by doctor',
    AppointmentRescheduled: 'Rescheduled',
    WaitlistOfferIssued: 'Waitlist seat offered',
    AppointmentReminder24h: 'Reminder: tomorrow',
    AppointmentReminder2h: 'Reminder: in 2 hours',
    AppointmentNoShow: 'Marked as missed',
  },
  STATUS: {
    SENT: ['Emailed', 'badge-secondary'],
    UNDELIVERABLE: ['Not emailed', 'badge-secondary'],
    FAILED: ['Retrying', 'badge-warning'],
    PENDING: ['Sending', 'badge-secondary'],
  },

  async load(url) {
    const list = document.getElementById('notificationsList');
    const loading = document.getElementById('notificationsLoading');
    const empty = document.getElementById('notificationsEmpty');
    const error = document.getElementById('notificationsError');
    loading.hidden = false;
    error.hidden = true;
    try {
      const response = await fetch(url);
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.message || data.error || 'Could not load notifications.');
      const items = data.notifications || [];
      empty.hidden = items.length > 0;
      list.replaceChildren(...items.map(item => this.render(item)));
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
    } finally {
      loading.hidden = true;
    }
  },

  render(item) {
    const card = document.createElement('article');
    card.className = 'notification-item';
    const header = document.createElement('div');
    header.className = 'notification-item-header';
    const title = document.createElement('strong');
    title.textContent = this.LABELS[item.event_type] || item.subject || 'Update';
    const [statusText, statusClass] = this.STATUS[item.status] || [item.status || '', 'badge-secondary'];
    const badge = document.createElement('span');
    badge.className = `badge ${statusClass}`;
    badge.textContent = statusText;
    const time = document.createElement('time');
    const created = new Date(Number(item.created_at) * 1000);
    time.dateTime = created.toISOString();
    time.textContent = created.toLocaleString();
    header.append(title, badge, time);
    const body = document.createElement('p');
    body.textContent = String(item.message || '').split('\n')[0];
    card.append(header, body);
    return card;
  },
};

/* Plain-language labels for database status codes, shared by every page. */
window.MediSlotStatus = {
  APPOINTMENT: {
    PENDING: ['Pending', 'badge-secondary'],
    CONFIRMED: ['Confirmed', 'badge-open'],
    COMPLETED: ['Completed', 'badge-primary'],
    NO_SHOW: ['Missed', 'badge-warning'],
    CANCELLED: ['Cancelled', 'badge-secondary'],
    CANCELLED_BY_PATIENT: ['Cancelled by patient', 'badge-secondary'],
    CANCELLED_BY_DOCTOR: ['Cancelled by doctor', 'badge-full'],
  },
  PAYMENT: {
    INITIATED: ['Due at clinic', 'badge-warning'],
    SUCCESS: ['Paid', 'badge-open'],
    FAILED: ['Failed', 'badge-full'],
    REFUNDED: ['Refunded', 'badge-secondary'],
  },
  REFUND: {
    PENDING: ['Pending', 'badge-warning'],
    PROCESSED: ['Processed', 'badge-open'],
    SUCCESS: ['Processed', 'badge-open'],
    FAILED: ['Failed', 'badge-full'],
  },

  pair(kind, code) {
    const key = String(code || '').toUpperCase();
    const fallback = key
      ? key.charAt(0) + key.slice(1).toLowerCase().replaceAll('_', ' ')
      : 'Not recorded';
    return this[kind]?.[key] || [fallback, 'badge-secondary'];
  },

  label(kind, code) {
    return this.pair(kind, code)[0];
  },

  /* Returns a badge element; safe to append, never uses innerHTML. */
  badge(kind, code) {
    const [text, tone] = this.pair(kind, code);
    const span = document.createElement('span');
    span.className = `badge ${tone}`;
    span.textContent = text;
    return span;
  },

  /* HTML string for template literals; text is escaped. */
  badgeHtml(kind, code) {
    const [text, tone] = this.pair(kind, code);
    const safe = String(text).replace(/[&<>"']/g, ch => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;' }[ch]
    ));
    return `<span class="badge ${tone}">${safe}</span>`;
  },
};

window.MediSlotText = {
  initials(name) {
    return String(name || '?').replace(/^dr\.?\s+/i, '').trim().split(/\s+/)
      .slice(0, 2).map(part => part[0] || '').join('').toUpperCase() || '?';
  },

  escape(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;' }[ch]
    ));
  },

  kind(value) {
    const names = { QUICK: 'Quick', STANDARD: 'Standard', DETAILED: 'Detailed', HEALTH_CAMP: 'Health camp' };
    return names[String(value || '').toUpperCase()] || String(value || 'Consultation');
  },
};

/* Small helpers for the doctor pages' page-level alert banners. */
window.MediSlotPageAlert = {
  show(id, message, type = 'success') {
    const host = document.getElementById(id);
    if (!host) return;
    host.innerHTML = '';
    const alert = document.createElement('div');
    alert.className = `alert alert-${type}`;
    alert.setAttribute('role', type === 'danger' ? 'alert' : 'status');
    const text = document.createElement('span');
    text.textContent = message;
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'alert-close';
    close.setAttribute('aria-label', 'Dismiss');
    close.textContent = '×';
    close.addEventListener('click', () => { host.hidden = true; });
    alert.append(text, close);
    host.hidden = false;
    host.appendChild(alert);
  },
};

/* Doctor pages: consultation type names by id (slots only carry the id). */
window.MediSlotDoctor = {
  _types: null,
  typeNames() {
    if (!this._types) {
      this._types = fetch('/api/doctor/consultation-types?all=true')
        .then(response => (response.ok ? response.json() : []))
        .then(data => {
          const list = Array.isArray(data) ? data : (data.consultation_types || []);
          return new Map(list.map(item => [String(item.id), MediSlotText.kind(item.kind)]));
        })
        .catch(() => new Map());
    }
    return this._types;
  },
};

/* ==========================================================================
   One HTML dialog for every confirmation and every "details" view, on both
   patient and doctor pages. Browser confirm()/alert() are never used.
   ========================================================================== */
window.MediSlotDialog = {
  _el: null,

  _dialog() {
    if (this._el) return this._el;
    const dialog = document.createElement('dialog');
    dialog.className = 'patient-dialog ms-dialog';
    dialog.setAttribute('aria-labelledby', 'msDialogTitle');
    dialog.innerHTML = `
      <div class="patient-dialog-header">
        <div>
          <h2 id="msDialogTitle"></h2>
          <p class="ms-dialog-subtitle" id="msDialogSubtitle"></p>
        </div>
        <button type="button" class="patient-dialog-close" data-ms-close aria-label="Close">&times;</button>
      </div>
      <div class="patient-dialog-body" id="msDialogBody"></div>
      <div class="patient-dialog-footer" id="msDialogFooter"></div>`;
    dialog.addEventListener('click', event => {
      if (event.target === dialog || event.target.closest('[data-ms-close]')) dialog.close('cancel');
    });
    document.body.appendChild(dialog);
    this._el = dialog;
    return dialog;
  },

  _open({ title, subtitle = '', body, buttons }) {
    const dialog = this._dialog();
    if (dialog.open) dialog.close('replaced');
    dialog.querySelector('#msDialogTitle').textContent = title;
    const sub = dialog.querySelector('#msDialogSubtitle');
    sub.textContent = subtitle;
    sub.hidden = !subtitle;
    dialog.querySelector('#msDialogBody').replaceChildren(...[].concat(body).filter(Boolean));
    dialog.querySelector('#msDialogFooter').replaceChildren(...buttons);
    dialog.returnValue = '';
    dialog.showModal();
    (buttons[buttons.length - 1] || dialog).focus();
    return dialog;
  },

  _button(label, className, onClick) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = `btn ${className}`;
    button.textContent = label;
    button.addEventListener('click', onClick);
    return button;
  },

  _text(message, className = 'ms-dialog-message') {
    const p = document.createElement('p');
    p.className = className;
    p.textContent = message;
    return p;
  },

  /* Resolves true only when the user presses the confirm button. */
  confirm({ title, message = '', confirmLabel = 'Confirm', cancelLabel = 'Go back', tone = 'primary' }) {
    return new Promise(resolve => {
      let answered = false;
      const finish = value => { if (!answered) { answered = true; resolve(value); } };
      const dialog = this._open({
        title,
        body: message ? this._text(message) : null,
        buttons: [
          this._button(cancelLabel, 'btn-secondary', () => dialog.close('cancel')),
          this._button(confirmLabel, tone === 'danger' ? 'btn-danger' : 'btn-primary', () => {
            finish(true);
            dialog.close('ok');
          }),
        ],
      });
      // A close event queued by a previous dialog can arrive after this one
      // opened; only a close that leaves the dialog shut counts as "no".
      const onClose = () => {
        if (dialog.open) return;
        dialog.removeEventListener('close', onClose);
        finish(false);
      };
      dialog.addEventListener('close', onClose);
    });
  },

  /* rows: [[label, value | Node]]; actions: [{ label, tone, onClick }] run after closing. */
  details({ title, subtitle = '', rows = [], note = '', actions = [] }) {
    const list = document.createElement('div');
    list.className = 'ms-detail-list';
    rows.filter(row => row && row[1] !== undefined && row[1] !== null && row[1] !== '').forEach(([label, value]) => {
      const row = document.createElement('div');
      row.className = 'patient-detail-row';
      const key = document.createElement('span');
      key.textContent = label;
      const val = document.createElement('strong');
      if (value instanceof Node) val.appendChild(value); else val.textContent = String(value);
      row.append(key, val);
      list.appendChild(row);
    });
    const tones = { danger: 'btn-outline-danger', primary: 'btn-primary', secondary: 'btn-secondary' };
    const dialog = this._open({
      title,
      subtitle,
      body: [list, note ? this._text(note, 'patient-dialog-note') : null],
      buttons: [
        ...actions.map(action => this._button(action.label, tones[action.tone] || 'btn-secondary', () => {
          dialog.close('action');
          action.onClick();
        })),
        this._button('Close', actions.length ? 'btn-secondary' : 'btn-primary', () => dialog.close('cancel')),
      ],
    });
    return dialog;
  },
};

/* ==========================================================================
   In-page form validation. Replaces the browser's own "Please fill out this
   field" bubbles on every form with a message inside the form.
   ========================================================================== */
window.MediSlotForms = {
  _label(field) {
    const fromLabel = field.labels && field.labels[0] && field.labels[0].childNodes[0]
      ? field.labels[0].childNodes[0].textContent : '';
    const label = fromLabel || field.getAttribute('aria-label') || field.placeholder || 'this field';
    return label.trim().replace(/\s*\*$/, '').toLowerCase();
  },

  message(field) {
    const v = field.validity;
    const label = this._label(field);
    const Label = label.charAt(0).toUpperCase() + label.slice(1);
    if (v.valueMissing) return field.tagName === 'SELECT' ? `Choose ${label}.` : `Enter ${label}.`;
    if (v.typeMismatch && field.type === 'email') return 'Enter a valid email address, like name@example.com.';
    if (v.typeMismatch || v.badInput) return `Enter a valid ${label}.`;
    if (v.tooShort) return `${Label} needs at least ${field.minLength} characters.`;
    if (v.tooLong) return `${Label} can be at most ${field.maxLength} characters.`;
    if (v.rangeUnderflow) return `${Label} must be ${field.min} or later.`.replace(' or later', field.type === 'number' ? ' or more' : ' or later');
    if (v.rangeOverflow) return `${Label} must be ${field.max} or ${field.type === 'number' ? 'less' : 'earlier'}.`;
    if (v.stepMismatch) return `${Label} must be a whole number.`;
    return `Check ${label}.`;
  },

  _errorBox(form) {
    let box = form.querySelector('[data-form-error]');
    if (!box) {
      box = document.createElement('div');
      box.className = 'patient-inline-error';
      box.setAttribute('role', 'alert');
      box.dataset.formError = '';
      box.hidden = true;
      const anchor = form.querySelector('.modal-footer, .form-actions, .patient-profile-actions, button[type="submit"]');
      if (anchor) anchor.before(box); else form.appendChild(box);
    }
    return box;
  },

  /* Returns true when valid; otherwise shows the first problem in the form. */
  check(form) {
    form.querySelectorAll('.is-invalid').forEach(field => field.classList.remove('is-invalid'));
    const invalid = [...form.elements].find(field => field.willValidate && !field.checkValidity());
    const box = this._errorBox(form);
    if (!invalid) {
      box.hidden = true;
      return true;
    }
    invalid.classList.add('is-invalid');
    box.textContent = this.message(invalid);
    box.hidden = false;
    invalid.focus();
    return false;
  },
};

document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('form').forEach(form => { form.noValidate = true; });
  // Capture phase on the document runs before each page's own submit handler.
  document.addEventListener('submit', event => {
    if (event.target instanceof HTMLFormElement && !MediSlotForms.check(event.target)) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);
  document.addEventListener('input', event => {
    const field = event.target;
    if (field.classList && field.classList.contains('is-invalid') && field.checkValidity()) {
      field.classList.remove('is-invalid');
    }
  });
});

/* ==========================================================================
   Doctor appointment details and actions, shared by Overview, Schedule and
   Appointments so a visit looks and behaves the same everywhere.
   appointment: { id, slot_start_utc, status, patient_name, patient_phone,
                  consultation_type_name, duration_minutes, fee_amount,
                  payment_status, refund_amount, reschedule_count }
   ========================================================================== */
window.MediSlotDoctorVisit = {
  async _post(url) {
    const response = await fetch(url, { method: 'POST' });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || data.message || 'The request failed.');
    return data;
  },

  /* Returns a success message, or null when the doctor backed out. */
  async cancel(appointment) {
    const ok = await MediSlotDialog.confirm({
      title: 'Cancel this appointment?',
      message: `${appointment.patient_name || 'The patient'} is notified and gets a full refund. The seat opens for others.`,
      confirmLabel: 'Cancel appointment',
      cancelLabel: 'Keep it',
      tone: 'danger',
    });
    if (!ok) return null;
    const result = await this._post(`/api/doctor/appointments/${encodeURIComponent(appointment.id)}/cancel`);
    return `Appointment cancelled. Refund recorded: ${MediSlotMoney.formatINR(result.refund_amount || 0, 0)}.`;
  },

  async close(appointment, action) {
    const complete = action === 'complete';
    const ok = await MediSlotDialog.confirm({
      title: complete ? 'Mark as completed?' : 'Mark as missed?',
      message: complete
        ? `${appointment.patient_name || 'The patient'} attended. The clinic payment is recorded as received.`
        : `${appointment.patient_name || 'The patient'} did not come. The no-show refund policy applies.`,
      confirmLabel: complete ? 'Mark completed' : 'Mark missed',
      cancelLabel: 'Go back',
    });
    if (!ok) return null;
    await this._post(`/api/doctor/appointments/${encodeURIComponent(appointment.id)}/${action}`);
    return complete ? 'Visit marked as completed.' : 'Visit marked as missed.';
  },

  /* Which actions apply right now, given status and start time. */
  actionsFor(appointment) {
    if (appointment.status !== 'CONFIRMED') return [];
    const started = new Date(MediSlotTime.normalize(appointment.slot_start_utc)).getTime() <= Date.now();
    return started ? ['complete', 'no-show'] : ['cancel'];
  },

  /* Runs one action; calls onDone(message) on success, onError(message) on failure. */
  async run(appointment, action, { onDone, onError }) {
    try {
      const message = action === 'cancel'
        ? await this.cancel(appointment)
        : await this.close(appointment, action);
      if (message) onDone(message);
    } catch (error) {
      onError(error.message);
    }
  },

  show(appointment, { timeZone, onDone, onError }) {
    const fee = Number(appointment.fee_amount || 0);
    const refund = Number(appointment.refund_amount || 0);
    const rows = [
      ['When', MediSlotTime.formatShort(appointment.slot_start_utc, timeZone)],
      ['Patient', appointment.patient_name || 'Patient'],
      ['Phone', appointment.patient_phone],
      ['Visit', [MediSlotText.kind(appointment.consultation_type_name || appointment.visit_name),
        appointment.duration_minutes ? `${appointment.duration_minutes} min` : ''].filter(Boolean).join(' · ')],
      ['Status', MediSlotStatus.badge('APPOINTMENT', appointment.status)],
      ['Fee', fee > 0 ? `${MediSlotMoney.formatINR(fee, 0)} · ${MediSlotStatus.label('PAYMENT', appointment.payment_status || 'INITIATED')}` : (appointment.fee_amount === undefined ? '' : 'Free')],
      ['Refund', refund > 0 ? MediSlotMoney.formatINR(refund, 0) : ''],
      ['Rescheduled', Number(appointment.reschedule_count || 0) ? `${appointment.reschedule_count} time${appointment.reschedule_count > 1 ? 's' : ''}` : ''],
    ];
    const labels = { cancel: ['Cancel appointment', 'danger'], complete: ['Mark completed', 'primary'], 'no-show': ['Mark missed', 'secondary'] };
    MediSlotDialog.details({
      title: appointment.patient_name || 'Appointment',
      subtitle: MediSlotTime.formatShort(appointment.slot_start_utc, timeZone),
      rows,
      actions: this.actionsFor(appointment).map(action => ({
        label: labels[action][0],
        tone: labels[action][1],
        onClick: () => this.run(appointment, action, { onDone, onError }),
      })),
    });
  },
};
