// Which sections of an album's page (#1277) or an artist's (#1438) are open. A
// section with a finding opens itself. Otherwise each is as it was last left,
// on this page or another of its kind, since a page redraws after every write
// and must not close one being read. Folding a finding away holds for this
// visit: the next may bring another.
//
// Included at the end of the page rather than fetched, so that the sections are
// as they were left before they are first painted. One without `data-fold`, an
// artist's Image, isn't remembered or opened from here: opening it asks others
// for images (#1400).
(() => {
    const FOLD = '.album-fold[data-fold]';
    const chosen = {};
    const latest = {};
    function foldKey(fold) { return 'harmonist-album-fold-' + fold.dataset.fold; }
    function hasFinding(fold) { return Boolean(fold.querySelector(':scope > summary [data-finding]')); }
    function restoreFold(fold) {
        if (fold.dataset.fold in chosen) return;
        let left = null;
        try { left = localStorage.getItem(foldKey(fold)); } catch (e) {}
        const remembered = left === 'open' || (fold.open && left !== 'folded');
        fold.open = hasFinding(fold) || (remembered && !fold.querySelector('[data-start-folded]'));
    }
    // A section new to the page is as it was last left. One that a swap has put
    // in another's place is as that one was, and opens for a finding.
    function meetFolds() {
        document.querySelectorAll(FOLD).forEach(fold => {
            const before = latest[fold.dataset.fold];
            latest[fold.dataset.fold] = fold;
            if (!before) restoreFold(fold);
            else if (before !== fold) fold.open = before.open;
            if (!fold.open && hasFinding(fold) && !(fold.dataset.fold in chosen)) fold.open = true;
        });
    }
    meetFolds();
    document.body.addEventListener('htmx:afterSwap', meetFolds);
    // Only the comparison knows whether every work is marked No lyrics.
    // Fold it for this visit unless the listener has already chosen or linked in.
    document.body.addEventListener('htmx:load', function (event) {
        if (event.target.id === 'lyrics-local') restoreFold(event.target.closest(FOLD));
    });
    // For something elsewhere on the page that leads into a section.
    function openFold(fold) {
        if (!fold) return;
        chosen[fold.dataset.fold] = fold.open = true;
    }
    function openLinked(hash) {
        const linked = hash.length > 1 && document.getElementById(hash.slice(1));
        if (linked) openFold(linked.closest(FOLD) || linked.querySelector(FOLD));
    }
    openLinked(window.location.hash);
    // The click, not `toggle`: that also fires for the ones opened here, which
    // nobody chose. A keyboard press is a click too.
    document.addEventListener('click', function (event) {
        const link = event.target.closest('a[href^="#"]');
        if (link) openLinked(link.getAttribute('href'));
        const fold = event.target.closest('.album-fold__head')?.parentElement;
        if (!fold?.matches(FOLD)) return;
        chosen[fold.dataset.fold] = !fold.open;
        try { localStorage.setItem(foldKey(fold), fold.open ? 'folded' : 'open'); } catch (e) {}
    });
    // An action in one part of the page can answer in another's section, such
    // as a refused Apply or the assignment editor. Captured, so the section is
    // open before the control's own handler moves focus into it.
    document.body.addEventListener('htmx:beforeRequest', function (event) {
        const fold = event.detail.target.closest(FOLD);
        if (fold && !fold.closest('section').contains(event.detail.elt)) openFold(fold);
    }, true);
})();
