// Manual picks and Don't suggest are independent. Submit only changed controls so
// decisions outside this search survive, including older revisions.
(() => {
    const versions = panel => Array.from(panel.querySelectorAll('[data-version]'));
    const chosen = row => row.hasAttribute('data-picked');

    function clearPick(row) {
        row.removeAttribute('data-picked');
        row.removeAttribute('data-suggested');
    }

    // Let quick arrow presses settle. Request only the visible version, once.
    // The replacement is either the excerpt or an explicit retry.
    let pending;
    function previewActive(chooser) {
        clearTimeout(pending);
        pending = setTimeout(() => {
            const preview = chooser.querySelector(
                '.art-row:has(:checked) + [data-lyric-panel] [data-version]:not([inert]) .lyrics-preview'
            );
            if (!preview?.getClientRects().length || preview.querySelector('[role="alert"]')) return;
            preview.querySelector('button[hx-post]:enabled')?.click();
        }, 150);
    }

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

    function collect(chooser) {
        const changes = [];
        for (const panel of chooser.querySelectorAll('[data-lyric-panel]')) {
            const saved = panel.querySelector('[data-saved]');
            const picked = panel.querySelector('[data-picked]');
            const edit = {track: panel.dataset.track, reject: [], allow: [], seen: {}};
            if (picked !== saved) edit.pick = picked ? Number(picked.dataset.version) : 0;
            for (const row of versions(panel)) {
                const box = row.querySelector('[data-dont-suggest]');
                if (!box) continue;
                const id = row.dataset.version;
                if (box.checked !== box.defaultChecked) {
                    edit[box.checked ? 'reject' : 'allow'].push(Number(id));
                }
                const digest = row.querySelector('[data-digest]');
                if (digest) edit.seen[id] = digest.dataset.digest;
            }
            if (picked !== saved || edit.reject.length || edit.allow.length) changes.push(edit);
        }
        chooser.querySelector('#lyrics-changes').value = JSON.stringify(changes);
        const save = chooser.querySelector('[data-save]');
        // A preview may finish during save. HTMX owns the button until it returns.
        if (!save.classList.contains('htmx-request')) save.disabled = !changes.length;
    }

    function update(chooser, changed) {
        // A decision affects one track. Only Reset touches every list.
        for (const panel of changed ? [changed] : chooser.querySelectorAll('[data-lyric-panel]')) {
            renderNext(panel);
            show(panel);
        }
        const choices = chooser.querySelectorAll('[data-picked]:not([data-suggested])').length;
        const suggestions = chooser.querySelectorAll('[data-suggested]').length;
        chooser.querySelector('[data-counts]').textContent = [
            choices || !suggestions ? `${choices} chosen` : '',
            suggestions ? `${suggestions} suggested` : '',
        ].filter(Boolean).join(' · ');
        chooser.querySelector('[data-reset]').disabled = !(choices || suggestions);
        collect(chooser);
    }

    // Only a fresh search can change the initial version. Leave the carousel
    // in its usual order, even if every version has been turned down.
    function restorePreferences(chooser) {
        for (const panel of chooser.querySelectorAll('[data-lyric-panel]')) {
            const first = panel.querySelector('[data-suggested]') ||
                panel.querySelector('[data-version]:has([data-dont-suggest]:not(:checked))');
            if (first) show(panel, first);
        }
        update(chooser);
        if (!chooser.hasAttribute('data-interrupted')) previewActive(chooser);
    }

    document.addEventListener('htmx:afterSwap', event => {
        const target = event.detail.target;
        if (target.id === 'lyrics-finder') {
            document.querySelector('#lyrics-save-error').textContent = '';
            const chooser = target.querySelector('[data-lyrics-chooser]:has([data-save])');
            if (chooser) restorePreferences(chooser);
        }
        if (target.matches('.lyrics-preview')) {
            const panel = target.closest('[data-lyric-panel]');
            if (chosen(target.closest('[data-version]'))) renderNext(panel);
            collect(panel.closest('[data-lyrics-chooser]'));
        }
    });

    document.addEventListener('change', event => {
        const input = event.target;
        if (input.matches('input[form="lyrics-lookup"], input[form="lyrics-embed"]')) {
            const grid = input.closest('.lyrics-summary');
            input.form.querySelector('button').disabled = !grid.querySelector('input[form="' + input.form.id + '"]:checked');
        } else if (input.matches('#lyrics-pick input[name="row"]')) {
            previewActive(input.closest('[data-lyrics-chooser]'));
        } else if (input.matches('[data-dont-suggest]')) {
            const chooser = input.closest('[data-lyrics-chooser]');
            const suggestion = input.closest('[data-suggested]');
            if (suggestion && input.checked) {
                clearPick(suggestion);
                update(chooser, input.closest('[data-lyric-panel]'));
            } else collect(chooser);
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
                show(panel, selected);
                selected.querySelector('.lyrics-preview button').click();
                return;
            }
            clearPick(selected);
            track.querySelector('input').focus();
            update(chooser, panel);
            return;
        }
        if (button.matches('[data-reset]')) {
            chooser.querySelectorAll('[data-picked]').forEach(clearPick);
            update(chooser);
            return;
        }
        if (button.matches('[data-step]')) {
            const panel = button.closest('[data-lyric-panel]');
            const rows = versions(panel);
            const index = rows.findIndex(row => !row.inert);
            show(panel, rows[index + Number(button.dataset.step)]);
            previewActive(chooser);
        } else if (button.matches('[data-choose]')) {
            const panel = button.closest('[data-lyric-panel]');
            panel.querySelectorAll('[data-picked]').forEach(clearPick);
            panel.querySelector('[data-version]:not([inert])').setAttribute('data-picked', '');
            update(chooser, panel);
        }
    });
})();
