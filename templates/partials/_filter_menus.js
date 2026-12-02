// The native filter menus: each hangs from the button that opens it, and one
// open when a background refresh lands stays open. User navigation replaces the
// choices and closes the menu as usual.
(function () {
    const rootId = {{ menu_root | tojson }};
    const refreshMarker = {{ refresh_marker | tojson }};
    const opener = menu => document.querySelector(`[popovertarget="${menu.id}"]`);

    // Placed from the button's box rather than with CSS anchors, which not
    // every supported browser has. The placement is inline style, which a
    // refresh's morph resets to the server's render along with every other
    // attribute while keeping the menu open, so an open menu is placed again
    // after each swap, from where its button now is (#1081).
    function place(menu) {
        const button = opener(menu);
        if (!button) return;
        const box = button.getBoundingClientRect();
        // 232: the menu's 14rem, kept 8px clear of the window's edge.
        menu.style.left = Math.max(8, Math.min(box.left, innerWidth - 232)) + 'px';
        menu.style.top = (box.bottom + 4) + 'px';
        menu.style.maxHeight = Math.max(80, innerHeight - box.bottom - 12) + 'px';
    }
    // `beforetoggle` doesn't bubble, so it is caught on the way down.
    document.addEventListener('beforetoggle', function (event) {
        if (event.newState === 'open' && event.target.matches('.library-update-menu')) {
            place(event.target);
        }
    }, true);

    let held = null;
    document.body.addEventListener('htmx:beforeSwap', function (event) {
        if (event.detail.target.id !== rootId) return;
        held = null;
        if (event.defaultPrevented || !event.detail.shouldSwap
                || !event.detail.requestConfig.elt.matches(refreshMarker)) return;
        const menu = event.detail.target.querySelector('.library-update-menu:popover-open');
        if (!menu) return;
        const focused = document.activeElement;
        const holdsFocus = focused === opener(menu) || menu.contains(focused);
        held = {
            id: menu.id,
            focusId: holdsFocus ? focused.id : '',
            focusHref: holdsFocus ? focused.getAttribute('href') : null,
        };
    });
    document.body.addEventListener('htmx:afterSwap', function (event) {
        if (event.detail.target.id !== rootId) return;
        event.detail.target.querySelectorAll('.library-update-menu:popover-open').forEach(place);
        if (!held) return;
        const {id, focusId, focusHref} = held;
        held = null;
        const menu = document.getElementById(id);
        if (!menu || menu.matches(':popover-open')) return;
        menu.showPopover();
        const focus = focusId ? document.getElementById(focusId)
            : Array.from(menu.querySelectorAll('a[href]')).find(a => a.getAttribute('href') === focusHref);
        focus?.focus({preventScroll: true});
    });
})();
