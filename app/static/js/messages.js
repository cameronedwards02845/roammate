// FR-MESS-009: new messages appear on the board without a reload.
//
// The board is rendered server-side. This script then polls
// main.poll_messages every few seconds for anything newer than the last
// message id it has, and appends what comes back. A hidden tab skips its
// polls and catches up as soon as it is shown again.
//
// FR-MESS-004 is re-checked on every poll, so a 403 means the viewer left
// or was removed (MemberLeft). Polling stops there rather than retrying. A
// 401 means the Clerk token lapsed; session.js renews it, so the next poll
// goes through.
//
// Posting goes through fetch, so the sender's own message appears without
// the page navigating. Starting a new topic is still a normal form post,
// because the page has to move to that topic's tab.
//
// FR-MESS-007: each poll also returns messages edited or deleted since the
// last one (the server's `now`, sent back as `since`), and those replace
// their row in place. The author's own messages get Edit, which swaps the
// text for a box in place, and Delete, which asks first (NFR-REL-002).
//
// Messages are built with the DOM rather than innerHTML, so a message body
// can never be read as markup (NFR-SECU: user text is data, not HTML).
(function () {
  'use strict';

  var list = document.getElementById('messages');
  if (!list || !list.dataset.pollUrl) return;

  var POLL_MS = 3000;
  var lastId = Number(list.dataset.lastId) || 0;
  var since = list.dataset.pollSince || '';
  var seen = new Set();
  list.querySelectorAll('li[data-id]').forEach(function (item) {
    seen.add(Number(item.dataset.id));
  });
  var timer = null;
  var inFlight = false;

  // The same markup activity.html renders for a message.
  function fill(item, message) {
    var meta = document.createElement('div');
    meta.className = 'meta';
    meta.textContent = message.author_name + ' \u00b7 ' + message.created_at;
    if (message.edited && !message.deleted) {
      var edited = document.createElement('span');
      edited.className = 'edited';
      edited.textContent = '(edited)';
      meta.append(' ', edited);
    }

    var body = document.createElement('div');
    body.className = message.deleted ? 'body deleted' : 'body';
    body.textContent = message.body;
    item.replaceChildren(meta, body);

    if (message.edit_url) {
      var actions = document.createElement('div');
      actions.className = 'message-actions';
      actions.dataset.editUrl = message.edit_url;
      actions.dataset.deleteUrl = message.delete_url;
      var edit = document.createElement('a');
      edit.href = '#m-' + message.id;
      edit.dataset.edit = '';
      edit.textContent = 'Edit';
      var remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'link-button';
      remove.dataset.delete = '';
      remove.textContent = 'Delete';
      actions.append(edit, remove);
      item.appendChild(actions);
    }
  }

  // Add a new message, or bring one already shown up to date.
  function render(message) {
    var item = list.querySelector('li[data-id="' + message.id + '"]');
    if (item) {
      // Never pull a message out from under its author mid-edit.
      if (!item.classList.contains('editing')) fill(item, message);
      return;
    }
    if (seen.has(message.id)) return;
    seen.add(message.id);

    var empty = list.querySelector('[data-empty]');
    if (empty) empty.remove();

    item = document.createElement('li');
    item.dataset.id = message.id;
    item.id = 'm-' + message.id;
    fill(item, message);
    list.appendChild(item);

    lastId = Math.max(lastId, message.id);
  }

  function poll() {
    if (inFlight || document.hidden) return;
    inFlight = true;

    fetch(list.dataset.pollUrl + '?after=' + lastId + '&since=' + encodeURIComponent(since), {
      credentials: 'same-origin',
      headers: { Accept: 'application/json' }
    })
      .then(function (response) {
        if (response.status === 403 || response.status === 404) {
          stop('You no longer have access to this board.');
          return;
        }
        if (!response.ok) return; // 401 or a server error: try again next tick
        return response.json().then(function (body) {
          body.messages.forEach(render);
          if (body.now) since = body.now;
        });
      })
      .catch(function () {
        // Network error: also just wait for the next tick.
      })
      .then(function () {
        inFlight = false;
      });
  }

  function stop(text) {
    clearInterval(timer);
    var note = document.createElement('li');
    note.className = 'muted';
    note.textContent = text;
    list.appendChild(note);
  }

  timer = setInterval(poll, POLL_MS);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) poll();
  });

  var form = document.getElementById('message-form');
  var textarea = document.getElementById('message-content');
  var newTopic = document.getElementById('new_forum_topic');
  var error = document.getElementById('message-error');
  var button = form.querySelector('button[type="submit"]');

  function showError(text) {
    error.textContent = text;
    error.hidden = false;
  }

  form.addEventListener('submit', function (event) {
    // A new topic goes through the normal post, which lands on its tab.
    if (newTopic.value.trim()) return;

    event.preventDefault();
    error.hidden = true;
    button.disabled = true;

    fetch(form.action, {
      method: 'POST',
      body: new FormData(form),
      credentials: 'same-origin',
      headers: { Accept: 'application/json' }
    })
      .then(function (response) {
        if (response.redirected) throw new Error('redirected');
        return response.json().then(function (body) {
          if (response.status !== 201) {
            showError(body.error || 'Could not send your message.');
            return;
          }
          render(body);
          textarea.value = '';
          textarea.focus();
        });
      })
      .catch(function () {
        showError('Could not send your message. Please try again.');
      })
      .then(function () {
        button.disabled = false;
      });
  });

  // --- FR-MESS-007 edit and delete --------------------------------------

  function send(url, data) {
    return fetch(url, {
      method: 'POST',
      body: data,
      credentials: 'same-origin',
      headers: { Accept: 'application/json' }
    }).then(function (response) {
      if (response.redirected) throw new Error('Your sign-in needs refreshing. Reload the page.');
      return response.json().then(function (body) {
        if (!response.ok) throw new Error(body.error || 'That did not work. Please try again.');
        return body;
      });
    });
  }

  function startEdit(item, actions) {
    var body = item.querySelector('.body');
    item.classList.add('editing');

    var box = document.createElement('textarea');
    box.maxLength = 500;
    box.value = body.textContent;
    box.setAttribute('aria-label', 'Edit message');
    var save = document.createElement('button');
    save.type = 'button';
    save.className = 'button small';
    save.textContent = 'Save';
    var cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'button secondary small';
    cancel.textContent = 'Cancel';
    var problem = document.createElement('p');
    problem.className = 'form-error';
    problem.hidden = true;
    var editor = document.createElement('div');
    editor.className = 'message-editor stack';
    var buttons = document.createElement('div');
    buttons.append(save, ' ', cancel);
    editor.append(box, problem, buttons);

    body.hidden = true;
    actions.hidden = true;
    item.insertBefore(editor, actions);
    box.focus();
    box.setSelectionRange(box.value.length, box.value.length);

    function stop() {
      editor.remove();
      body.hidden = false;
      actions.hidden = false;
      item.classList.remove('editing');
    }

    function commit() {
      var data = new FormData();
      data.append('message-content', box.value);
      save.disabled = true;
      send(actions.dataset.editUrl, data)
        .then(function (message) { stop(); fill(item, message); })
        .catch(function (failure) {
          problem.textContent = failure.message;
          problem.hidden = false;
          save.disabled = false;
        });
    }

    save.addEventListener('click', commit);
    cancel.addEventListener('click', stop);
    box.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') stop();
      if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) commit();
    });
  }

  // One listener for every message, including ones added by polling.
  list.addEventListener('click', function (event) {
    var target = event.target;
    var actions = target.closest('.message-actions');
    if (!actions) return;
    var item = actions.closest('li');

    if (target.matches('[data-edit]')) {
      event.preventDefault();
      if (!item.classList.contains('editing')) startEdit(item, actions);
    } else if (target.matches('[data-delete]')) {
      event.preventDefault();
      if (!confirm('Delete this message? Everyone will see "Message deleted by author" instead.')) return;
      target.disabled = true;
      send(actions.dataset.deleteUrl, new FormData())
        .then(function (message) { fill(item, message); })
        .catch(function (failure) {
          target.disabled = false;
          showError(failure.message);
        });
    }
  });

})();
