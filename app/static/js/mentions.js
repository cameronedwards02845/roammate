// FR-MESS-008: an @ picker on the message board.
//
// Typing @ opens a list of the activity's other members; typing more
// filters it ("@gr" -> Grace Hopper, "@hop" too, since any part of the name
// matches its start). Arrow keys move, Enter or Tab picks, Escape closes,
// and a click picks as well. Picking writes "@First Last " into the
// message, the form notifications.find_mentions always recognises, so what
// the picker inserts is exactly what the server will notify.
//
// The names arrive as JSON in #mention-members (user text, so never
// interpolated into script) and are rendered with textContent, never
// innerHTML. Without script the board still works: typing @Name by hand is
// matched the same way on the server.
(function () {
  'use strict';

  var textarea = document.getElementById('message-content');
  var list = document.getElementById('mention-list');
  var source = document.getElementById('mention-members');
  if (!textarea || !list || !source) return;

  var names;
  try {
    names = JSON.parse(source.textContent);
  } catch (error) {
    return;
  }
  if (!names.length) return;

  var MAX_SHOWN = 8;
  var MAX_QUERY = 40;
  var shown = [];       // the names currently in the list
  var active = -1;      // index of the highlighted one
  var token = null;     // {start, end} of the "@query" being typed

  // The "@query" ending at the caret, if one is being typed: an @ at the
  // start or after whitespace, then up to one space (for "First Last") and
  // no newline. Returns null otherwise.
  function currentToken() {
    var caret = textarea.selectionStart;
    if (caret !== textarea.selectionEnd) return null;
    var before = textarea.value.slice(0, caret);
    var at = before.lastIndexOf('@');
    if (at < 0) return null;
    if (at > 0 && !/\s/.test(before.charAt(at - 1))) return null;   // grace@hopper
    var query = before.slice(at + 1);
    if (query.length > MAX_QUERY || /[\n@]/.test(query) || (query.match(/ /g) || []).length > 1) {
      return null;
    }
    return { start: at, end: caret, query: query.toLowerCase() };
  }

  function matches(query) {
    var found = names.filter(function (name) {
      var lower = name.toLowerCase();
      if (lower.indexOf(query) === 0) return true;
      // Any word of the name: "@hop" finds Grace Hopper.
      return query.indexOf(' ') < 0 && lower.split(/\s+/).some(function (word) {
        return word.indexOf(query) === 0;
      });
    });
    found.sort(function (a, b) {
      var aWhole = a.toLowerCase().indexOf(query) === 0 ? 0 : 1;
      var bWhole = b.toLowerCase().indexOf(query) === 0 ? 0 : 1;
      return aWhole - bWhole || a.localeCompare(b);
    });
    return found.slice(0, MAX_SHOWN);
  }

  function close() {
    list.hidden = true;
    list.replaceChildren();
    shown = [];
    active = -1;
    token = null;
    textarea.setAttribute('aria-expanded', 'false');
    textarea.removeAttribute('aria-activedescendant');
  }

  function highlight(index) {
    active = index;
    Array.prototype.forEach.call(list.children, function (item, i) {
      var on = i === index;
      item.classList.toggle('active', on);
      item.setAttribute('aria-selected', on ? 'true' : 'false');
      if (on) {
        textarea.setAttribute('aria-activedescendant', item.id);
        item.scrollIntoView({ block: 'nearest' });
      }
    });
  }

  function open(found) {
    shown = found;
    list.replaceChildren.apply(list, found.map(function (name, i) {
      var item = document.createElement('li');
      item.id = 'mention-option-' + i;
      item.setAttribute('role', 'option');
      item.textContent = name;
      // mousedown, not click: it fires before the textarea loses focus, and
      // preventing it keeps the caret where it was.
      item.addEventListener('mousedown', function (event) {
        event.preventDefault();
        pick(i);
      });
      item.addEventListener('mousemove', function () {
        if (active !== i) highlight(i);
      });
      return item;
    }));
    list.hidden = false;
    textarea.setAttribute('aria-expanded', 'true');
    highlight(0);
  }

  function update() {
    token = currentToken();
    if (!token) return close();
    var found = matches(token.query);
    if (!found.length) return close();
    var keep = shown.length && shown.join('\n') === found.join('\n') ? active : 0;
    open(found);
    highlight(keep);
  }

  function pick(index) {
    var name = shown[index];
    if (!name || !token) return;
    var value = textarea.value;
    var insert = '@' + name + ' ';
    // Swallow a space already after the caret, so picking mid-sentence
    // does not leave two.
    var rest = value.slice(token.end).replace(/^ /, '');
    textarea.value = value.slice(0, token.start) + insert + rest;
    var caret = token.start + insert.length;
    textarea.setSelectionRange(caret, caret);
    close();
    textarea.focus();
  }

  textarea.addEventListener('input', update);
  textarea.addEventListener('click', update);
  textarea.addEventListener('keyup', function (event) {
    // The caret moved without the text changing.
    if (/^(ArrowLeft|ArrowRight|Home|End)$/.test(event.key)) update();
  });
  textarea.addEventListener('blur', close);

  textarea.addEventListener('keydown', function (event) {
    if (list.hidden) return;
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      highlight((active + 1) % shown.length);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      highlight((active - 1 + shown.length) % shown.length);
    } else if (event.key === 'Enter' || event.key === 'Tab') {
      event.preventDefault();
      pick(active);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      close();
    }
  });

  // messages.js clears the box after a post; drop any open list with it.
  var form = textarea.form;
  if (form) form.addEventListener('submit', close);
})();
