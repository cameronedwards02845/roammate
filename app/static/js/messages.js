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
// The board opens scrolled to the newest message and follows new ones while
// the reader is at the bottom; scrolled up to read history, it stays put.
// Message boxes grow with their text, and Cmd/Ctrl+Enter posts or saves.
//
// Messages are built with the DOM rather than innerHTML, so a message body
// can never be read as markup (NFR-SECU: user text is data, not HTML).
// @mentions are highlighted the way notifications.highlight_mentions does on
// the server: the names come from #board-members, and each match becomes a
// span whose text is set with textContent.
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

  // --- @mention highlighting (mirrors notifications.highlight_mentions) ---

  var mentionPattern = null;
  var myForms = new Set();
  var mentionsReady = false;

  // Read lazily: #board-members comes after this script in the page, so it
  // does not exist yet while the script is first running.
  function loadMentions() {
    if (mentionsReady) return;
    var source = document.getElementById('board-members');
    if (!source) return;
    mentionsReady = true;
    var data;
    try { data = JSON.parse(source.textContent); } catch (error) { return; }

    // Every full name, plus a first name alone when nobody else has it.
    function forms(names) {
      var firsts = {};
      names.forEach(function (n) {
        var f = n.split(/\s+/)[0].toLowerCase();
        firsts[f] = (firsts[f] || 0) + 1;
      });
      var out = new Set(names);
      names.forEach(function (n) {
        var f = n.split(/\s+/)[0];
        if (firsts[f.toLowerCase()] === 1) out.add(f);
      });
      return Array.from(out).sort(function (a, b) { return b.length - a.length; });
    }
    function escapeRegExp(text) { return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }

    var names = (data.names || []).filter(Boolean);
    if (!names.length) return;
    mentionPattern = new RegExp('(^|[^\\w])@(' + forms(names).map(escapeRegExp).join('|') + ')(?![\\w])', 'gi');
    if (data.me) forms([data.me]).forEach(function (f) { myForms.add(f.toLowerCase()); });
  }

  function setBody(element, text) {
    loadMentions();
    element.replaceChildren();
    if (!mentionPattern) { element.textContent = text; return; }
    var last = 0, match;
    mentionPattern.lastIndex = 0;
    while ((match = mentionPattern.exec(text)) !== null) {
      var at = match.index + match[1].length;
      element.append(text.slice(last, at));
      var span = document.createElement('span');
      span.className = myForms.has(match[2].toLowerCase()) ? 'mention mention-me' : 'mention';
      span.textContent = '@' + match[2];
      element.append(span);
      last = at + 1 + match[2].length;
    }
    element.append(text.slice(last));
  }

  // --- the markup activity.html renders for a message ----------------------

  function fill(item, message) {
    var head = document.createElement('div');
    head.className = 'message-head';
    var author = document.createElement('span');
    author.className = 'author';
    author.textContent = message.author_name;
    var time = document.createElement('time');
    time.className = 'time';
    time.textContent = message.created_at;
    head.append(author, ' ', time);
    if (message.edited && !message.deleted) {
      var edited = document.createElement('span');
      edited.className = 'edited';
      edited.textContent = 'edited';
      head.append(' ', edited);
    }

    if (message.edit_url) {
      item.classList.add('mine');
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
      head.appendChild(actions);
    }

    var body = document.createElement('div');
    if (message.deleted) {
      body.className = 'body deleted';
      body.textContent = message.body;
    } else {
      body.className = 'body';
      setBody(body, message.body);
    }
    item.replaceChildren(head, body);
  }

  // --- scrolling and growing boxes --------------------------------------------

  function atBottom() {
    return list.scrollHeight - list.scrollTop - list.clientHeight < 40;
  }

  function toBottom() {
    list.scrollTop = list.scrollHeight;
  }

  // A textarea as tall as its text, up to its CSS max-height.
  function autosize(box) {
    box.style.height = 'auto';
    box.style.height = box.scrollHeight + 2 + 'px';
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

    var follow = atBottom();
    item = document.createElement('li');
    item.className = 'message';
    item.dataset.id = message.id;
    item.id = 'm-' + message.id;
    fill(item, message);
    list.appendChild(item);
    if (follow) toBottom();

    lastId = Math.max(lastId, message.id);
  }

  function poll() {
    if (inFlight || document.hidden) return;
    inFlight = true;
    var url = list.dataset.pollUrl;

    fetch(url + '?after=' + lastId + '&since=' + encodeURIComponent(since), {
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
          // The topic was switched while this was in flight: not ours.
          if (url !== list.dataset.pollUrl) return;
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

  // --- switching topic in place ----------------------------------------------

  // Tabs carry their topic's poll URL. Hovering or focusing a tab starts the
  // fetch, so by the click it is usually there; a fetched topic is kept for
  // a few seconds. Back and Forward switch topic the same way.
  var tabs = Array.prototype.slice.call(document.querySelectorAll('.topic-tabs a[data-poll-url]'));
  var topicCache = new Map();         // poll URL -> {at, promise}
  var TOPIC_FRESH_MS = 8000;

  function fetchTopic(pollUrl) {
    var hit = topicCache.get(pollUrl);
    if (hit && Date.now() - hit.at < TOPIC_FRESH_MS) return hit.promise;
    var promise = fetch(pollUrl + '?after=0&recent=1', {
      credentials: 'same-origin', headers: { Accept: 'application/json' }
    }).then(function (response) {
      if (!response.ok || response.redirected) throw new Error('topic ' + response.status);
      return response.json();
    });
    promise.catch(function () { topicCache.delete(pollUrl); });
    topicCache.set(pollUrl, { at: Date.now(), promise: promise });
    return promise;
  }

  function showTopic(tab, push) {
    if (tab.classList.contains('active')) return Promise.resolve();
    return fetchTopic(tab.dataset.pollUrl).then(function (body) {
      tabs.forEach(function (other) {
        var on = other === tab;
        other.classList.toggle('active', on);
        if (on) other.setAttribute('aria-current', 'page');
        else other.removeAttribute('aria-current');
      });
      form.querySelector('input[name="forum_topic"]').value = tab.dataset.topic;
      error.hidden = true;

      list.dataset.pollUrl = tab.dataset.pollUrl;
      list.replaceChildren();
      seen.clear();
      lastId = 0;
      since = body.now || '';
      if (!body.messages.length) {
        var empty = document.createElement('li');
        empty.className = 'muted board-empty';
        empty.dataset.empty = '';
        empty.textContent = 'No messages yet. Say hello!';
        list.appendChild(empty);
      }
      body.messages.forEach(render);
      toBottom();
      if (push) history.pushState({ topic: tab.dataset.topic }, '', tab.href);
    }).catch(function () {
      window.location.href = tab.href;      // do what the link would have done
    });
  }

  tabs.forEach(function (tab) {
    function warm() { fetchTopic(tab.dataset.pollUrl).catch(function () {}); }
    tab.addEventListener('mouseenter', warm);
    tab.addEventListener('focus', warm);
    tab.addEventListener('click', function (event) {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return;
      event.preventDefault();
      showTopic(tab, true);
    });
  });

  window.addEventListener('popstate', function () {
    var here = window.location.pathname;
    var tab = tabs.find(function (t) { return new URL(t.href).pathname === here; }) || tabs[0];
    if (tab) showTopic(tab, false);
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

  // Renew the minute-long sign-in token first (session.js), so a POST sent
  // with fetch never arrives signed out.
  function renew() {
    return window.RoamMateSession ? window.RoamMateSession.renew() : Promise.resolve();
  }

  textarea.addEventListener('input', function () { autosize(textarea); });
  textarea.addEventListener('keydown', function (event) {
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !event.defaultPrevented) {
      event.preventDefault();
      form.requestSubmit();
    }
  });

  // Open on the newest message, unless the address points at one.
  var target = window.location.hash && document.getElementById(window.location.hash.slice(1));
  if (target && list.contains(target)) target.scrollIntoView({ block: 'center' });
  else toBottom();

  form.addEventListener('submit', function (event) {
    // A new topic goes through the normal post, which lands on its tab.
    if (newTopic.value.trim()) return;

    event.preventDefault();
    error.hidden = true;
    button.disabled = true;

    renew().then(function () {
      return fetch(form.action, {
        method: 'POST',
        body: new FormData(form),
        credentials: 'same-origin',
        headers: { Accept: 'application/json' }
      });
    })
      .then(function (response) {
        if (response.redirected) throw new Error('redirected');
        return response.json().then(function (body) {
          if (response.status !== 201) {
            showError(body.error || 'Could not send your message.');
            return;
          }
          render(body);
          toBottom();                       // your own message, always
          textarea.value = '';
          autosize(textarea);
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
    return renew().then(function () {
      return fetch(url, {
        method: 'POST',
        body: data,
        credentials: 'same-origin',
        headers: { Accept: 'application/json' }
      });
    }).then(function (response) {
      if (response.redirected) throw new Error('Your sign-in needs refreshing. Reload the page.');
      return response.json().then(function (body) {
        if (!response.ok) throw new Error(body.error || 'That did not work. Please try again.');
        return body;
      });
    });
  }

  // The message turns into a card holding a box with its text, a hint and
  // Cancel / Save -- the same layout activity.html renders without script.
  function startEdit(item, actions) {
    var body = item.querySelector('.body');
    item.classList.add('editing');

    var box = document.createElement('textarea');
    box.maxLength = 500;
    box.rows = 2;
    box.value = body.textContent;
    box.setAttribute('aria-label', 'Edit message');

    var problem = document.createElement('p');
    problem.className = 'form-error';
    problem.hidden = true;

    var hint = document.createElement('span');
    hint.className = 'editor-hint muted';
    hint.textContent = 'Esc to cancel · ⌘↵ to save';
    var cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'button secondary small';
    cancel.textContent = 'Cancel';
    var save = document.createElement('button');
    save.type = 'button';
    save.className = 'button small';
    save.textContent = 'Save';
    var footer = document.createElement('div');
    footer.className = 'editor-footer';
    footer.append(hint, cancel, save);

    var editor = document.createElement('div');
    editor.className = 'message-editor';
    editor.append(box, problem, footer);

    body.hidden = true;
    actions.hidden = true;
    item.appendChild(editor);
    autosize(box);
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
    box.addEventListener('input', function () { autosize(box); });
    box.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') { event.preventDefault(); stop(); }
      if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) { event.preventDefault(); commit(); }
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
