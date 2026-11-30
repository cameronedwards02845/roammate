// FR-PE-011: invite people by account, from a search dialog on the activity
// page's "Invite people" panel.
//
// Typing searches main.search_people (name, year and photo only; people at
// the organizer's university). Each result says whether an invite makes
// sense: already in, already invited, or why they could not join. Invite
// posts to main.invite_account, which notifies them in-app.
//
// Names come from users, so everything is set with textContent, never as
// markup. Without script the panel still invites by email and link; the
// "Find people" button stays hidden.
(function () {
  'use strict';

  var dialog = document.getElementById('invite-people-dialog');
  var opener = document.querySelector('[data-invite-people]');
  if (!dialog || !opener || typeof dialog.showModal !== 'function') return;

  var input = document.getElementById('invite-people-search');
  var results = dialog.querySelector('[data-invite-people-results]');
  var status = dialog.querySelector('[data-invite-people-status]');
  var searchUrl = dialog.dataset.searchUrl;
  var inviteUrl = dialog.dataset.inviteUrl;
  var timer = null;
  var latest = 0;        // only the newest search may fill the list
  var invitedAny = false;

  var LABELS = { member: 'Already in', invited: 'Invited' };

  function renew() {
    return window.RoamMateSession ? window.RoamMateSession.renew() : Promise.resolve();
  }

  function say(text) {
    status.textContent = text;
    status.hidden = !text;
  }

  function row(person) {
    var item = document.createElement('li');

    var photo = document.createElement('img');
    photo.className = 'invite-people-photo';
    photo.src = person.photo_url;
    photo.alt = '';
    item.appendChild(photo);

    var who = document.createElement('span');
    who.className = 'name';
    who.textContent = person.name;
    if (person.school_year) {
      var year = document.createElement('span');
      year.className = 'muted';
      year.textContent = ' · ' + person.school_year;
      who.appendChild(year);
    }
    item.appendChild(who);

    if (person.status === 'available') {
      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'button small';
      button.textContent = 'Invite';
      button.addEventListener('click', function () { invite(person, button); });
      item.appendChild(button);
    } else {
      var note = document.createElement('span');
      note.className = 'muted invite-people-note';
      note.textContent = person.status === 'ineligible'
        ? person.reason : LABELS[person.status] || '';
      item.appendChild(note);
    }
    return item;
  }

  function search() {
    var query = input.value.trim();
    var mine = ++latest;
    if (query.length < 2) {
      results.replaceChildren();
      say('People at your university appear here.');
      return;
    }
    say('Searching…');
    renew().then(function () {
      return fetch(searchUrl + '?q=' + encodeURIComponent(query), {
        credentials: 'same-origin', headers: { Accept: 'application/json' }
      });
    }).then(function (response) {
      return response.json().then(function (body) {
        if (!response.ok) throw new Error((body.errors || [])[0] || 'Search failed.');
        return body;
      });
    }).then(function (body) {
      if (mine !== latest) return;
      results.replaceChildren.apply(results, body.people.map(row));
      say(body.people.length ? '' : 'Nobody by that name.');
    }).catch(function (failure) {
      if (mine !== latest) return;
      results.replaceChildren();
      say(failure.message || 'Search failed. Try again.');
    });
  }

  function invite(person, button) {
    button.disabled = true;
    var data = new FormData();
    data.append('user_id', person.id);
    renew().then(function () {
      return fetch(inviteUrl, {
        method: 'POST', body: data, credentials: 'same-origin',
        headers: { Accept: 'application/json' }
      });
    }).then(function (response) {
      if (response.redirected) throw new Error('Your sign-in needs refreshing. Reload the page.');
      return response.json().then(function (body) {
        if (!response.ok) throw new Error((body.errors || [])[0] || 'That did not work.');
        return body;
      });
    }).then(function () {
      invitedAny = true;
      button.textContent = 'Invited ✓';
      button.className = 'button secondary small';
    }).catch(function (failure) {
      button.disabled = false;
      say(failure.message);
    });
  }

  opener.hidden = false;
  opener.querySelector('[data-open-invite-people]').addEventListener('click', function () {
    dialog.showModal();
    input.focus();
  });

  input.addEventListener('input', function () {
    clearTimeout(timer);
    timer = setTimeout(search, 250);
  });

  dialog.querySelector('[data-close-dialog]').addEventListener('click', function () {
    dialog.close();
  });
  // A click on the backdrop lands on the dialog itself; so does one on its
  // padding, so check it was really outside the box.
  dialog.addEventListener('click', function (event) {
    if (event.target !== dialog) return;
    var box = dialog.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right ||
        event.clientY < box.top || event.clientY > box.bottom) dialog.close();
  });
  // The pending-invites list is rendered by the server; show the new ones.
  dialog.addEventListener('close', function () {
    if (invitedAny) window.location.reload();
  });
})();
