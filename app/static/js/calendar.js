// EXT-CAL-001: the activity calendar, without page reloads.
//
//   - Month arrows swap in the panel from main.calendar_panel instead of
//     navigating. Months already seen, and the ones either side of the one
//     shown, are fetched ahead and kept, so changing month is instant. The
//     address bar keeps ?month= in step, so a reload lands on the same month.
//     PageUp / PageDown change month while focus is in the calendar.
//   - Hovering an event shows its details in a popup; clicking pins it open
//     (that is the touch-screen path), Escape or a click elsewhere closes it.
//   - Organizers can click a day to add a planning event on it, in a dialog.
//     Adding or removing re-fetches the panel in place.
//
// Every arrow, form and link in the panel still works without this script.
// Event details come from data-* attributes and are shown with textContent,
// never innerHTML; the panel itself is server-rendered markup from our own
// route (main.calendar_panel), escaped by Jinja.
(function () {
  'use strict';

  var section = document.getElementById('calendar');
  if (!section) return;
  var panel = document.getElementById('calendar-panel');
  var popover = document.getElementById('calendar-popover');
  var dialog = document.getElementById('calendar-dialog');
  var panelUrl = section.dataset.panelUrl;
  var canPlan = Boolean(section.dataset.canPlan) && Boolean(dialog);

  var cache = new Map();          // "YYYY-MM" -> Promise of panel HTML
  section.classList.add('calendar-live');

  // --- session --------------------------------------------------------------

  function renew() {
    return window.RoamMateSession ? window.RoamMateSession.renew() : Promise.resolve();
  }

  function post(url, data) {
    return renew().then(function () {
      return fetch(url, {
        method: 'POST', body: data, credentials: 'same-origin',
        headers: { Accept: 'application/json' }
      });
    }).then(function (response) {
      if (response.redirected) throw new Error('Your sign-in needs refreshing. Reload the page.');
      return response.json().then(function (body) {
        if (!response.ok) throw new Error((body.errors || [])[0] || 'That did not work. Please try again.');
        return body;
      });
    });
  }

  // --- months ---------------------------------------------------------------

  function currentMonth() {
    var head = panel.querySelector('[data-current-month]');
    return head ? head.dataset.currentMonth : null;
  }

  function fetchPanel(month) {
    if (!cache.has(month)) {
      var request = fetch(panelUrl + '?month=' + encodeURIComponent(month), {
        credentials: 'same-origin', headers: { Accept: 'text/html' }
      }).then(function (response) {
        if (!response.ok || response.redirected) throw new Error('panel ' + response.status);
        return response.text();
      });
      request.catch(function () { cache.delete(month); });
      cache.set(month, request);
    }
    return cache.get(month);
  }

  function prefetchNeighbours() {
    panel.querySelectorAll('a[data-month]').forEach(function (link) {
      fetchPanel(link.dataset.month).catch(function () {});
    });
  }

  // Called after every swap: things only the live calendar has.
  function prepare() {
    if (canPlan) {
      panel.querySelectorAll('.calendar-hint').forEach(function (hint) { hint.hidden = false; });
    }
    prefetchNeighbours();
  }

  function showMonth(month, fallbackHref) {
    hidePopover();
    return fetchPanel(month).then(function (html) {
      panel.innerHTML = html;
      var url = new URL(window.location.href);
      url.searchParams.set('month', month);
      url.hash = 'calendar';
      history.replaceState(null, '', url);
      prepare();
    }).catch(function () {
      // Could not fetch it: do what the link would have done.
      if (fallbackHref) window.location.href = fallbackHref;
    });
  }

  function refresh(month) {
    cache.clear();       // the planning-events list is on every month
    return showMonth(month || currentMonth());
  }

  // --- the event popup -------------------------------------------------------

  var hoverTimer = null;
  var pinned = null;     // the event button whose popup was clicked open
  var showing = null;    // the event button the popup is showing
  var returningFocus = false;

  function fill(button) {
    var data = button.dataset;
    var fields = { kind: data.kind, title: data.title, when: data.when,
                   where: data.where ? 'Meet at ' + data.where : '',
                   notes: data.notes, by: data.by };
    Object.keys(fields).forEach(function (name) {
      var element = popover.querySelector('[data-field="' + name + '"]');
      element.textContent = fields[name] || '';
      element.hidden = !fields[name];
    });
    var remove = popover.querySelector('.calendar-popover-remove');
    remove.hidden = !data.removeUrl;
    if (data.removeUrl) remove.action = data.removeUrl;
    popover.classList.toggle('event', data.kind !== 'Activity');
  }

  function place(button) {
    var box = section.getBoundingClientRect();
    var target = button.getBoundingClientRect();
    var width = popover.offsetWidth;
    var left = Math.min(Math.max(target.left - box.left, 8), box.width - width - 8);
    var top = target.bottom - box.top + 6;
    // Above the event instead when it would run off the bottom of the window.
    if (target.bottom + popover.offsetHeight + 12 > window.innerHeight &&
        target.top - popover.offsetHeight - 6 > 0) {
      top = target.top - box.top - popover.offsetHeight - 6;
    }
    popover.style.left = left + 'px';
    popover.style.top = top + 'px';
  }

  function showPopover(button) {
    clearTimeout(hoverTimer);
    showing = button;
    fill(button);
    popover.hidden = false;
    place(button);
    button.setAttribute('aria-expanded', 'true');
  }

  function hidePopover() {
    clearTimeout(hoverTimer);
    if (showing) showing.setAttribute('aria-expanded', 'false');
    popover.hidden = true;
    pinned = null;
    showing = null;
  }

  function eventButton(target) {
    return target.closest && target.closest('button.calendar-item');
  }

  // Hover: a short delay in and out, so the popup does not flicker while the
  // pointer crosses the grid, and can be reached to use its Remove button.
  section.addEventListener('mouseover', function (event) {
    var button = eventButton(event.target);
    if (button && !pinned) {
      clearTimeout(hoverTimer);
      hoverTimer = setTimeout(function () { showPopover(button); }, 120);
    } else if (popover.contains(event.target)) {
      clearTimeout(hoverTimer);
    }
  });

  section.addEventListener('mouseout', function (event) {
    if (pinned) return;
    var from = eventButton(event.target) || (popover.contains(event.target) ? popover : null);
    if (!from) return;
    var to = event.relatedTarget;
    if (to && (popover.contains(to) || eventButton(to) === showing)) return;
    clearTimeout(hoverTimer);
    hoverTimer = setTimeout(hidePopover, 200);
  });

  // Keyboard: Tab onto an event shows it, like hovering -- but not when
  // Escape has just closed the popup and handed focus back to that event.
  section.addEventListener('focusin', function (event) {
    var button = eventButton(event.target);
    if (button && pinned !== button && !returningFocus) showPopover(button);
  });

  // --- clicks ---------------------------------------------------------------

  section.addEventListener('click', function (event) {
    var target = event.target;

    var link = target.closest('a[data-month]');
    if (link) {
      event.preventDefault();
      showMonth(link.dataset.month, link.href);
      return;
    }

    var button = eventButton(target);
    if (button) {
      event.preventDefault();
      if (pinned === button) { hidePopover(); return; }
      showPopover(button);
      pinned = button;
      return;
    }

    if (popover.contains(target)) return;

    var day = canPlan && target.closest('.calendar-grid.plannable td[data-date]:not(.past)');
    if (day) {
      hidePopover();
      openDialog(day);
      return;
    }

    if (pinned) hidePopover();
  });

  document.addEventListener('click', function (event) {
    if (pinned && !section.contains(event.target)) hidePopover();
  });

  section.addEventListener('keydown', function (event) {
    if (event.key === 'Escape' && !popover.hidden) {
      var back = showing;
      hidePopover();
      if (back) {
        returningFocus = true;
        back.focus();
        returningFocus = false;
      }
    } else if ((event.key === 'PageUp' || event.key === 'PageDown') && !dialogOpen()) {
      var link = panel.querySelectorAll('a[data-month]')[event.key === 'PageUp' ? 0 : 1];
      if (link) {
        event.preventDefault();
        showMonth(link.dataset.month, link.href);
      }
    }
  });

  // --- removing an event (the list's Remove buttons and the popup's) ---------

  section.addEventListener('submit', function (event) {
    var form = event.target;
    var removing = form.matches('[data-remove], .calendar-popover-remove');
    if (!removing && form !== (dialog && dialog.querySelector('form'))) return;
    event.preventDefault();
    if (removing) removeEvent(form); else addEvent(form);
  });

  function removeEvent(form) {
    if (!confirm('Remove this event? It also comes out of members’ subscribed calendars.')) return;
    var month = currentMonth();
    post(form.action, new FormData()).then(function () {
      hidePopover();
      return refresh(month);
    }).catch(function () {
      // Let the server say what went wrong, the way it would without script.
      HTMLFormElement.prototype.submit.call(form);
    });
  }

  // --- adding an event by clicking a day -------------------------------------

  function dialogOpen() {
    return Boolean(dialog && dialog.open);
  }

  function field(name) {
    return dialog.querySelector('[data-field="' + name + '"]');
  }

  function openDialog(day) {
    var form = dialog.querySelector('form');
    form.reset();
    form.dataset.date = day.dataset.date;
    field('day').textContent = day.dataset.label;
    field('error').hidden = true;
    dialog.showModal();
    form.querySelector('[name="title"]').focus();
  }

  if (dialog) {
    var start = dialog.querySelector('#dialog-start');
    var end = dialog.querySelector('#dialog-end');

    // Keep the end an hour after the start until someone sets it themselves.
    start.addEventListener('change', function () {
      if (!start.value || (end.value && end.value > start.value)) return;
      var parts = start.value.split(':');
      var hour = (Number(parts[0]) + 1) % 24;
      end.value = (hour < 10 ? '0' : '') + hour + ':' + parts[1];
    });

    dialog.querySelector('[data-close-dialog]').addEventListener('click', function () {
      dialog.close();
    });
    // A click on the backdrop lands on the dialog element itself -- but so
    // does one on the dialog's own padding, so check it was really outside.
    dialog.addEventListener('click', function (event) {
      if (event.target !== dialog) return;
      var box = dialog.getBoundingClientRect();
      var inside = event.clientX >= box.left && event.clientX <= box.right &&
                   event.clientY >= box.top && event.clientY <= box.bottom;
      if (!inside) dialog.close();
    });
  }

  function addEvent(form) {
    var date = form.dataset.date;
    form.querySelector('[name="start_at"]').value = date + 'T' + start.value;
    form.querySelector('[name="end_at"]').value = date + 'T' + end.value;
    var submit = form.querySelector('button[type="submit"]');
    submit.disabled = true;
    field('error').hidden = true;

    post(form.action, new FormData(form)).then(function (body) {
      dialog.close();
      return refresh(body.month);
    }).catch(function (failure) {
      field('error').textContent = failure.message;
      field('error').hidden = false;
    }).then(function () {
      submit.disabled = false;
    });
  }

  // The page's own render counts as the current month's cached copy.
  var first = currentMonth();
  if (first) cache.set(first, Promise.resolve(panel.innerHTML));
  prepare();
})();
