// Choices belong to the results currently on screen. Each file has its own
// panel, even when two tracks share an LRCLIB record. Keeping the state on
// those controls lets closing the finder preserve a draft and a new search
// discard it. Only the Preview button asks for words, through HTMX.
(() => {
    const versions = panel => Array.from(panel.querySelectorAll('[data-version]'));
    const excluded = row => row.querySelector('[data-exclude]').checked;
    const chosen = row => row.querySelector('[data-choose]')?.getAttribute('aria-pressed') === 'true';

    function setChoice(row, value) {
        const button = row.querySelector('[data-choose]');
        if (!button) return;
        button.disabled = value || excluded(row);
        button.setAttribute('aria-pressed', String(value));
        button.querySelector('[data-action]').textContent = value ? 'In Next' : 'Use';
    }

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
        if (!list) return;
        list.selectedIndex = index;
        rows.forEach((row, i) => { row.hidden = i !== index; });
        for (const button of panel.querySelectorAll('[data-step]')) {
            button.disabled = step(rows, index, Number(button.dataset.step)) === -1;
        }
    }

    // A status can add a line to the last visible row, especially on a
    // phone. Scroll just the track list, keeping the preview in place.
    function revealTrack(input) {
        if (!input) return;
        const label = input.closest('[data-lyric-row]');
        const list = label.parentElement;
        const row = label.getBoundingClientRect();
        const frame = list.getBoundingClientRect();
        if (row.bottom > frame.bottom) list.scrollTop += row.bottom - frame.bottom;
        else if (row.top < frame.top) list.scrollTop += row.top - frame.top;
    }

    function renderNext(panel) {
        const chooser = panel.closest('[data-lyrics-chooser]');
        const track = chooser.querySelector(`[data-lyric-row="${panel.dataset.lyricPanel}"]`);
        const rows = versions(panel);
        const selected = rows.find(chosen);
        const count = rows.filter(excluded).length;
        track.querySelector('[data-exclusions]').textContent = count ? `${count} excluded` : '';
        track.querySelector('[data-unchanged]').hidden = !!selected;
        track.querySelector('[data-next]').hidden = !selected;
        track.querySelector('[data-selection]').textContent = selected
            ? `${selected.dataset.timing} · #${selected.dataset.version}` : '';
        const words = track.querySelector('[data-next-words]');
        const excerpt = selected?.querySelector('[data-read]');
        words.replaceChildren();
        if (excerpt) words.append(excerpt.cloneNode(true));
    }

    function update(chooser, changed) {
        // A decision affects one track. Only Reset touches every list.
        for (const panel of changed ? [changed] : chooser.querySelectorAll('[data-lyric-panel]')) {
            const rows = versions(panel);
            const list = panel.querySelector('[data-versions]');
            renderNext(panel);
            if (!list) continue;
            rows.forEach((row, i) => {
                const option = list.options[i];
                const prefix = chosen(row) ? 'Chosen · ' : excluded(row) ? 'Excluded · ' : '';
                option.textContent = prefix + option.dataset.caption;
            });
            show(panel, list.selectedIndex);
        }
        const choices = chooser.querySelectorAll('[data-choose][aria-pressed="true"]').length;
        const exclusions = chooser.querySelectorAll('[data-exclude]:checked').length;
        chooser.querySelector('[data-counts]').textContent =
            `${choices} chosen · ${exclusions} excluded`;
        chooser.querySelector('[data-reset]').disabled = !(choices || exclusions);
        revealTrack(chooser.querySelector('input[name="lyric-track"]:checked'));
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
        if (input.name === 'lyric-track') {
            for (const panel of chooser.querySelectorAll('[data-lyric-panel]')) {
                panel.hidden = panel.dataset.lyricPanel !== input.value;
            }
            revealTrack(input);
        } else if (input.matches('[data-versions]')) {
            show(input.closest('[data-lyric-panel]'), input.selectedIndex);
        } else if (input.matches('[data-exclude]')) {
            setChoice(input.closest('[data-version]'), false);
            update(chooser, input.closest('[data-lyric-panel]'));
        }
    });

    document.addEventListener('click', event => {
        const button = event.target.closest('button');
        const chooser = button?.closest('[data-lyrics-chooser]');
        if (!chooser) return;
        if (button.matches('[data-read]')) {
            const dialog = chooser.querySelector('[data-lyrics-dialog]');
            dialog.querySelector('h3').textContent = button.closest('[data-title]').dataset.title;
            dialog.querySelector('[data-credit]').textContent = button.dataset.credit;
            dialog.querySelector('[data-body]').textContent = button.querySelector('[data-full]').textContent;
            dialog.showModal();
            dialog.scrollTop = 0;
            return;
        }
        if (button.matches('[data-drop]')) {
            const track = button.closest('[data-lyric-row]');
            const panel = chooser.querySelector(`[data-lyric-panel="${track.dataset.lyricRow}"]`);
            setChoice(versions(panel).find(chosen), false);
            track.querySelector('input').focus();
            update(chooser, panel);
            return;
        }
        if (button.matches('[data-reset]')) {
            for (const row of versions(chooser)) {
                row.querySelector('[data-exclude]').checked = false;
                setChoice(row, false);
            }
            update(chooser);
            return;
        }
        const panel = button.closest('[data-lyric-panel]');
        if (button.matches('[data-step]')) {
            const index = panel.querySelector('[data-versions]').selectedIndex;
            show(panel, step(versions(panel), index, Number(button.dataset.step)));
        } else if (button.matches('[data-choose]')) {
            const clicked = button.closest('[data-version]');
            for (const row of versions(panel)) setChoice(row, row === clicked);
            update(chooser, panel);
        }
    });
})();
