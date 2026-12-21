// Next is an explicit choice for the current search. Don't suggest is a
// separate preference for this file and LRCLIB record on this album page.
(() => {
    const dontSuggest = new Set();
    const versions = panel => Array.from(panel.querySelectorAll('[data-version]'));
    const chosen = row => row.hasAttribute('data-picked');

    function show(panel, version = panel.querySelector('[data-version]:not([inert])')) {
        const action = panel.querySelector('.art-pick__for');
        action.toggleAttribute('data-done', chosen(version));
        action.querySelector('[data-choose]').disabled = !version.querySelector('.lyrics-preview');
        const position = panel.querySelector('[data-position]');
        if (!position) return;
        const rows = versions(panel);
        const index = rows.indexOf(version);
        rows.forEach(row => { row.inert = row !== version; });
        position.textContent = `${index + 1} of ${rows.length}`;
        panel.querySelector('[data-step="-1"]').disabled = index === 0;
        panel.querySelector('[data-step="1"]').disabled = index === rows.length - 1;
    }

    function renderNext(panel) {
        const chooser = panel.closest('[data-lyrics-chooser]');
        const track = chooser.querySelector(`[data-lyric-row="${panel.dataset.lyricPanel}"]`);
        const selected = panel.querySelector('[data-picked]');
        track.querySelector('[data-empty]').hidden = !!selected;
        track.querySelector('[data-next]').hidden = !selected;
        const words = track.querySelector('[data-next-words]');
        words.querySelector('[data-read]')?.remove();
        const facts = track.querySelector('[data-next-facts]');
        facts.replaceChildren();
        if (!selected) return;
        facts.append(selected.querySelector('.art-row__facts').cloneNode(true));
        const excerpt = selected.querySelector('[data-read]');
        const preview = words.querySelector('[data-next-preview]');
        preview.hidden = !!excerpt;
        preview.setAttribute('aria-label', `Preview LRCLIB #${selected.dataset.version}`);
        if (excerpt) words.append(excerpt.cloneNode(true));
    }

    function update(chooser, changed) {
        // A decision affects one track. Only Reset touches every list.
        for (const panel of changed ? [changed] : chooser.querySelectorAll('[data-lyric-panel]')) {
            renderNext(panel);
            show(panel);
        }
        const choices = chooser.querySelectorAll('[data-picked]').length;
        chooser.querySelector('[data-counts]').textContent = `${choices} chosen`;
        chooser.querySelector('[data-reset]').disabled = !choices;
    }

    // Only a fresh search can change the initial version. Leave the carousel
    // in its usual order, even if every version has been turned down.
    function restorePreferences(finder) {
        for (const panel of finder.querySelectorAll('[data-lyric-panel]')) {
            const rows = versions(panel);
            let first;
            for (const row of rows) {
                const box = row.querySelector('[data-dont-suggest]');
                box.checked = dontSuggest.has(box.dataset.dontSuggest);
                if (!first && !box.checked && row.querySelector('.lyrics-preview')) first = row;
            }
            if (first && rows[0].querySelector('[data-dont-suggest]').checked) show(panel, first);
        }
    }

    // A listener can choose on timing alone and fetch the preview later.
    document.addEventListener('htmx:afterSwap', event => {
        const target = event.detail.target;
        if (target.id === 'lyrics-finder' && dontSuggest.size) restorePreferences(target);
        if (target.matches('.lyrics-preview') && chosen(target.closest('[data-version]'))) {
            renderNext(target.closest('[data-lyric-panel]'));
        }
    });

    document.addEventListener('change', event => {
        const input = event.target;
        if (!input.matches('[data-dont-suggest]')) return;
        if (input.checked) dontSuggest.add(input.dataset.dontSuggest);
        else dontSuggest.delete(input.dataset.dontSuggest);
    });

    document.addEventListener('click', event => {
        const button = event.target.closest('button');
        if (!button) return;
        if (button.matches('#album-lyrics [data-read]')) {
            const dialog = button.closest('#album-lyrics').querySelector('[data-lyrics-dialog]');
            dialog.querySelector('h3').textContent = button.closest('[data-title]').dataset.title;
            dialog.querySelector('[data-credit]').textContent = button.dataset.credit;
            dialog.querySelector('[data-body]').textContent = button.querySelector('[data-full]').textContent;
            dialog.showModal();
            dialog.scrollTop = 0;
            return;
        }
        const chooser = button.closest('[data-lyrics-chooser]');
        if (!chooser) return;
        // The shared row step has selected the next radio. Its panel has its
        // own controls, so keep keyboard focus with the arrow that moved.
        if (button.matches('[data-art-step]') && event.detail === 0) {
            const row = chooser.querySelector('input[name="row"]:checked');
            const panel = chooser.querySelector(`[data-lyric-panel="${row.value}"]`);
            const arrow = panel.querySelector(`[data-art-step="${button.dataset.artStep}"]`);
            (arrow.disabled ? row : arrow).focus();
            return;
        }
        if (button.matches('[data-next-preview], [data-drop]')) {
            const track = button.closest('[data-lyric-row]');
            const panel = chooser.querySelector(`[data-lyric-panel="${track.dataset.lyricRow}"]`);
            const selected = panel.querySelector('[data-picked]');
            if (button.matches('[data-next-preview]')) {
                // Use the same request, including its retry and in-flight state.
                track.querySelector('input').click();
                show(panel, selected);
                selected.querySelector('.lyrics-preview button').click();
                return;
            }
            selected.removeAttribute('data-picked');
            track.querySelector('input').focus();
            update(chooser, panel);
            return;
        }
        if (button.matches('[data-reset]')) {
            for (const row of versions(chooser)) row.removeAttribute('data-picked');
            update(chooser);
            return;
        }
        if (button.matches('[data-step]')) {
            const panel = button.closest('[data-lyric-panel]');
            const rows = versions(panel);
            const index = rows.findIndex(row => !row.inert);
            show(panel, rows[index + Number(button.dataset.step)]);
        } else if (button.matches('[data-choose]')) {
            const panel = button.closest('[data-lyric-panel]');
            for (const row of versions(panel)) row.toggleAttribute('data-picked', !row.inert);
            update(chooser, panel);
        }
    });
})();
