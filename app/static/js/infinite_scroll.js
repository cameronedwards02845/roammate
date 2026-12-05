// FR-AD-006: infinite scroll for the home feed and browse.
//
// A paged grid is a `[data-infinite]` card grid followed by a "Load more"
// link (main/_load_more.html) to the next page. When the link scrolls into
// view this fetches the same URL with partial=1, which answers
// {"html": cards, "next": url or null}, appends the cards and points the link
// at the next page, or removes it after the last. Without script the link
// still works, as an ordinary page.
(function () {
  'use strict';

  var grid = document.querySelector('[data-infinite]');
  var link = document.querySelector('[data-load-more]');
  if (!grid || !link || !('IntersectionObserver' in window)) return;

  var loading = false;

  function load() {
    if (loading) return;
    loading = true;
    var url = new URL(link.href, window.location.href);
    url.searchParams.set('partial', '1');

    fetch(url, { headers: { Accept: 'application/json' }, credentials: 'same-origin' })
      .then(function (response) {
        if (!response.ok) throw new Error(response.status);
        return response.json();
      })
      .then(function (page) {
        grid.insertAdjacentHTML('beforeend', page.html);
        if (page.next) {
          link.href = page.next;
          // A short page (clashes hidden) can leave the link still in view,
          // which does not fire the observer again; observing anew does.
          observer.unobserve(link);
          observer.observe(link);
        } else {
          observer.disconnect();
          link.parentNode.remove();
        }
      })
      .catch(function () {
        // Leave the link for a click, which loads the next page in full.
        observer.disconnect();
      })
      .finally(function () {
        loading = false;
      });
  }

  var observer = new IntersectionObserver(function (entries) {
    if (entries.some(function (entry) { return entry.isIntersecting; })) load();
  }, { rootMargin: '400px 0px' });

  observer.observe(link);
})();
