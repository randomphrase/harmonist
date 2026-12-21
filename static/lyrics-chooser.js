// Choices belong to the results currently on screen. Each file has its own
// panel, even when two tracks share an LRCLIB record. Keeping the state on
// those controls preserves a draft until the next search. Only the Preview
// button asks for words, through HTMX.
(() => {
    const versions = panel => Array.from(panel.querySelectorAll('[data-version]'));
    const excluded = row => row.querySelector('[data-exclude]').checked;
    const chosen = row => row.hasAttribute('data-picked');

    // Arrows pass over excluded versions. The list always includes them so
    // the listener can return to a version and take back the exclusion.
    function step(rows, index, direction) {
        for (let i = index + direction; rows[i]; i += direction) {
            if (!excluded(rows[i])) return i;
        }
        return -1;
    }

    function show(panel, index) {
        const rows = versions(panel);
        const list = panel.querySelector('[data-versions]');
        const action = panel.querySelector('.art-pick__for');
        action.toggleAttribute('data-done', chosen(rows[index]));
        action.querySelector('[data-choose]').disabled =
            excluded(rows[index]) || !rows[index].querySelector('.lyrics-preview');
        if (!list) return;
        list.selectedIndex = index;
        rows.forEach((row, i) => { row.inert = i !== index; });
        for (const button of panel.querySelectorAll('[data-step]')) {
            button.disabled = step(rows, index, Number(button.dataset.step)) === -1;
        }
    }

    function renderNext(panel) {
        const chooser = panel.closest('[data-lyrics-chooser]');
        const track = chooser.querySelector(`[data-lyric-row="${panel.dataset.lyricPanel}"]`);
        const rows = versions(panel);
        const selected = rows.find(chosen);
        const count = rows.filter(excluded).length;
        track.querySelector('[data-exclusions]').textContent = count ? `${count} excluded` : '';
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
            const rows = versions(panel);
            const list = panel.querySelector('[data-versions]');
            renderNext(panel);
            if (!list) {
                show(panel, 0);
                continue;
            }
            rows.forEach((row, i) => {
                const option = list.options[i];
                const prefix = chosen(row) ? '✓ ' : excluded(row) ? 'Excluded · ' : '';
                option.textContent = prefix + option.dataset.caption;
            });
            show(panel, list.selectedIndex);
        }
        const choices = chooser.querySelectorAll('[data-picked]').length;
        const exclusions = chooser.querySelectorAll('[data-exclude]:checked').length;
        chooser.querySelector('[data-counts]').textContent =
            `${choices} chosen · ${exclusions} excluded`;
        chooser.querySelector('[data-reset]').disabled = !(choices || exclusions);
    }

    // A listener can choose on timing alone and fetch the preview later.
    document.addEventListener('htmx:afterSwap', event => {
        const target = event.detail.target;
        if (target.matches('.lyrics-preview') && chosen(target.closest('[data-version]'))) {
            renderNext(target.closest('[data-lyric-panel]'));
        }
    });

    document.addEventListener('change', event => {
        const input = event.target;
        const chooser = input.closest('[data-lyrics-chooser]');
        if (!chooser) return;
        if (input.matches('[data-versions]')) {
            show(input.closest('[data-lyric-panel]'), input.selectedIndex);
        } else if (input.matches('[data-exclude]')) {
            input.closest('[data-version]').removeAttribute('data-picked');
            update(chooser, input.closest('[data-lyric-panel]'));
        }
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
                show(panel, versions(panel).indexOf(selected));
                selected.querySelector('.lyrics-preview button').click();
                return;
            }
            selected.removeAttribute('data-picked');
            track.querySelector('input').focus();
            update(chooser, panel);
            return;
        }
        if (button.matches('[data-reset]')) {
            for (const row of versions(chooser)) {
                row.querySelector('[data-exclude]').checked = false;
                row.removeAttribute('data-picked');
            }
            update(chooser);
            return;
        }
        if (button.matches('[data-step]')) {
            const panel = button.closest('[data-lyric-panel]');
            const index = panel.querySelector('[data-versions]').selectedIndex;
            show(panel, step(versions(panel), index, Number(button.dataset.step)));
        } else if (button.matches('[data-choose]')) {
            const panel = button.closest('[data-lyric-panel]');
            for (const row of versions(panel)) row.toggleAttribute('data-picked', !row.inert);
            update(chooser, panel);
        }
    });
})();
