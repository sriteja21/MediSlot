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
