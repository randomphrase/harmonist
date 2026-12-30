// Apply all of Next, but only changes to Don’t suggest. Versions outside the
// search (including earlier revisions) keep their preferences.
(() => {
    const versions = panel => Array.from(panel.querySelectorAll('[data-mark], [data-version], [data-copy]'));
    const visibleChoice = panel => panel.querySelector(':is([data-mark], [data-version]):not([inert])');
    const chosen = row => row.hasAttribute('data-picked');

    const activeCopy = panel => panel.previousElementSibling.querySelector('[data-target]:has(:checked)');
    const selectedVersion = (panel, copy) => copy.dataset.replacement
        ? panel.querySelector(`[data-version="${copy.dataset.replacement}"]`) : null;
    function languageCodes(target) {
        const group = target.querySelector('[data-languages]');
        if (group.hasAttribute('data-preserved')) return undefined;
        return Array.from(group.querySelectorAll('[data-code]'), pill => pill.dataset.code);
    }

    // A group shares one results panel. Give the heading and each copy a grid
    // line so the picker stays aligned when a neighbour's metadata wraps.
    function numberRows(chooser) {
        let line = 1; // Current / Next
        for (const track of chooser.querySelectorAll('[data-lyric-row]')) {
            const copies = track.querySelector('[data-removals]:has([data-target])');
            for (const row of copies ? copies.children : [track]) {
                const radio = row.querySelector('input[name="row"]');
                line++;
                if (radio) radio.dataset.line = line;
            }
        }
        chooser.querySelector('.art-layout').style.setProperty('--art-layout-rows', line + 1);
        const checked = chooser.querySelector('input[name="row"]:checked');
        if (checked) positionPicker(checked);
    }

    function positionPicker(input) {
        const panel = input.closest('[data-lyric-row]').nextElementSibling;
        panel.style.setProperty('--art-pick-row', input.dataset.line);
        show(panel);
    }

    function clearPick(row) {
        row.removeAttribute('data-picked');
        row.removeAttribute('data-suggested');
    }

    function checkUpgrade(panel, row) {
        if (!row.matches('[data-word-upgrade], [data-timed-upgrade]') || proposal(row)) return;
        // A shared preview can rule out a later candidate before we reach it.
        // Only advance a draft the listener hasn't changed.
        row.removeAttribute('data-word-upgrade');
        row.removeAttribute('data-timed-upgrade');
        if (!row.hasAttribute('data-suggested')) return;
        clearPick(row);
        const next = panel.querySelector(':is([data-word-upgrade], [data-timed-upgrade]):not(:has(:checked))');
        if (next) {
            next.setAttribute('data-picked', '');
            next.setAttribute('data-suggested', '');
        }
        const visible = visibleChoice(panel);
        show(panel, next && visible === row ? next : visible);
    }

    // Keep just one request in flight. Re-read the current choices after each
    // response so browsing takes priority and a discarded draft leaves the queue.
    let pending;
    function previewNext(chooser) {
        if (!chooser?.isConnected) return;
        clearTimeout(pending);
        pending = setTimeout(() => {
            if (!chooser.getClientRects().length || chooser.hasAttribute('data-interrupted') ||
                chooser.querySelector('button.htmx-request')) return;
            const waiting = '.lyrics-preview:not(:has([role="alert"])) button[hx-post]:enabled';
            const active = '.art-row:has(:checked) + [data-lyric-panel] [data-version]:not([inert])';
            const button = chooser.querySelector(`${active} ${waiting}`) ||
                chooser.querySelector(`[data-picked] ${waiting}`) ||
                chooser.querySelector(`[data-check-copies] ${waiting}`);
            button?.click();
        }, 150);
    }

    function show(panel, version = visibleChoice(panel)) {
        const marked = version.hasAttribute('data-mark');
        const action = panel.querySelector('.art-pick__for');
        if (action) {
            const copy = activeCopy(panel);
            action.toggleAttribute('data-done', copy ? selectedVersion(panel, copy) === version : chosen(version));
            action.querySelector('[data-choose]').disabled = panel.hasAttribute('data-locked') ||
                (!marked && !version.querySelector('.lyrics-preview'));
        }
        const position = panel.querySelector('[data-position]');
        if (!position) return;
        const rows = versions(panel);
        const index = rows.indexOf(version);
        rows.forEach(row => { row.inert = row !== version; });
        // No lyrics precedes the first result without changing LRCLIB numbering.
        const offset = rows[0].hasAttribute('data-mark') ? 1 : 0;
        if (offset) panel.querySelector('[data-mark-label]').hidden = index !== 1;
        const count = rows.length - offset;
        position.textContent = marked
            ? `${count} LRCLIB result${count === 1 ? '' : 's'}`
            : `${index + 1 - offset} of ${count}`;
        panel.querySelector('[data-step="-1"]').disabled = index === 0;
        panel.querySelector('[data-step="1"]').disabled = index === rows.length - 1;
    }

    // The dialog is shared. Edit a draft until Done, so Escape cancels.
    const languageDefaults = new WeakMap();

    function clearSearch(dialog) {
        const input = dialog.querySelector('input');
        htmx.trigger(input, 'htmx:abort');
        input.value = '';
        dialog.querySelector('#lyrics-language-results').replaceChildren();
        input.focus();
    }

    function addLanguage(dialog, code, name) {
        const list = dialog.querySelector('[data-selected-languages]');
        if (list.querySelector(`[data-code="${code}"]`)) return;
        // Multiple languages stands in for the whole list until the languages are named.
        if (code === 'mul') list.replaceChildren();
        else list.querySelector('[data-code="und"], [data-code="mul"]')?.remove();
        if (code === 'und') {
            list.append(dialog.querySelector('[data-undetermined]').content.cloneNode(true));
            return;
        }
        const chip = dialog.querySelector('[data-removable-language]').content.firstElementChild.cloneNode(true);
        chip.dataset.code = code;
        chip.querySelector('span').textContent = name;
        chip.setAttribute('aria-label', 'Remove ' + name);
        list.append(chip);
    }

    function finishLanguages(chooser, dialog) {
        const group = chooser.querySelector(`#${dialog.dataset.group}`);
        if (!languageDefaults.has(group)) languageDefaults.set(group, group.cloneNode(true));
        const template = dialog.querySelector('[data-undetermined]').content.firstElementChild;
        group.removeAttribute('data-preserved');
        group.replaceChildren();
        for (const chip of dialog.querySelectorAll('[data-selected-languages] [data-code]')) {
            const pill = template.cloneNode(true);
            pill.title = pill.dataset.code = chip.dataset.code;
            pill.textContent = chip.querySelector('span')?.textContent || chip.textContent;
            group.append(pill);
        }
        dialog.close();
        collect(chooser);
    }

    function proposal(version) {
        const digest = version.querySelector('[data-upgrades]');
        const key = version.closest('[data-lyric-panel]').dataset.track;
        return digest && JSON.parse(digest.dataset.upgrades)[key];
    }

    // A shared preview can arrive out of order. Resolve candidates in picker
    // order and stop requesting records once every possible target is settled.
    function suggestCopies(panel, track) {
        const free = new Map();
        for (const copy of track.querySelectorAll('[data-target]:not([data-reviewed], [data-replacement])')) {
            if (!copy.querySelector('[data-staged]')) free.set(copy.dataset.target, copy);
        }
        for (const row of panel.querySelectorAll('[data-check-copies]')) {
            const targets = row.dataset.checkCopies.split(' ');
            if (targets.some(id => free.has(id)) && !row.querySelector(':checked')) {
                if (!row.querySelector('[data-digest]')) break;
                const [position] = proposal(row) || [];
                const copy = free.get(String(position));
                if (copy) {
                    copy.dataset.replacement = row.dataset.version;
                    copy.setAttribute('data-suggested', '');
                    free.delete(copy.dataset.target);
                }
            }
            row.removeAttribute('data-check-copies');
        }
    }

    function reviewCopy(copy) {
        copy.setAttribute('data-reviewed', '');
        copy.removeAttribute('data-suggested');
        delete copy.dataset.replacement;
    }

    function renderNext(panel) {
        const track = panel.previousElementSibling;
        if (track.querySelector('[data-removals]')) {
            suggestCopies(panel, track);
            // A version can be chosen for more than one copy.
            for (const version of versions(panel)) {
                version.toggleAttribute('data-picked', !!track.querySelector(`[data-replacement="${version.dataset.version}"]`));
            }
            for (const copy of track.querySelectorAll('[data-target]')) {
                renderChoice(copy, selectedVersion(panel, copy));
            }
        } else renderChoice(track, panel.querySelector('[data-picked]'));
    }

    function renderChoice(track, selected) {
        track.querySelector('[data-empty]').hidden = !!selected;
        track.querySelector('[data-next]').hidden = !selected;
        const marked = !!selected?.hasAttribute('data-mark');
        track.toggleAttribute('data-marked', marked);
        const language = track.querySelector('[data-lyric-language]');
        if (language) {
            language.hidden = marked;
            // Preview responses can replace the facts while the listener edits.
            const group = language.querySelector('[data-languages]');
            // A timing suggestion keeps even a private frame language. Only an
            // explicit edit should send a new list of codes to Apply.
            if (track.matches('[data-target][data-suggested]') && !languageDefaults.has(group)) {
                const pills = track.querySelectorAll(':scope > [data-lyric-credit] [data-code]');
                if (pills.length) {
                    languageDefaults.set(group, group.cloneNode(true));
                    group.setAttribute('data-preserved', '');
                    group.replaceChildren(...Array.from(pills, pill => pill.cloneNode(true)));
                }
            } else if ((!selected || marked || group.hasAttribute('data-preserved') &&
                       !track.hasAttribute('data-suggested')) && languageDefaults.has(group)) {
                group.replaceWith(languageDefaults.get(group));
                languageDefaults.delete(group);
            }
        }
        const words = track.querySelector('[data-next-words]');
        words.hidden = marked;
        words.querySelector('[data-read]')?.remove();
        const heading = track.querySelector('[data-next-heading]');
        const facts = track.querySelector('[data-next-facts]');
        heading.replaceChildren();
        facts.replaceChildren();
        if (!selected) return;
        heading.append(selected.querySelector('.lyric-heading').cloneNode(true));
        if (marked) {
            facts.append(track.querySelector('[data-mark-facts]').content.cloneNode(true));
            return;
        }
        facts.append(selected.querySelector('.art-row__facts').cloneNode(true));
        const [, kind] = proposal(selected) || [];
        if (kind && (track.hasAttribute('data-suggested') || selected.hasAttribute('data-suggested'))) {
            facts.querySelector('[data-lyric-credit]').after(kind === 'Timing' ? ' · Same words' : ' · Text differs');
        }
        const excerpt = selected.querySelector('[data-read]');
        const preview = words.querySelector('[data-next-preview]');
        preview.hidden = !!excerpt;
        preview.setAttribute('aria-label', `Preview LRCLIB #${selected.dataset.version}`);
        if (excerpt) words.append(excerpt.cloneNode(true));
    }

    function stageRemoval(button, remove) {
        button.removeAttribute('data-suggested');
        button.toggleAttribute('data-staged', remove);
        button.setAttribute('aria-label', (remove ? 'Keep ' : 'Remove ') + button.dataset.label);
        button.title = remove ? 'Keep this copy' : 'Remove this copy on Apply';
    }

    function collect(chooser) {
        const changes = [];
        let choices = 0;
        for (const panel of chooser.querySelectorAll('[data-lyric-panel]')) {
            const picked = panel.querySelector('[data-picked]');
            const edit = {track: panel.dataset.track, reject: [], allow: [], seen: {}};
            const copies = panel.previousElementSibling.querySelectorAll('[data-replacement]');
            if (copies.length) choices += Array.from(copies).filter(c => !c.hasAttribute('data-suggested')).length;
            else if (picked && !picked.hasAttribute('data-suggested')) choices++;
            if (copies.length) {
                edit.replacements = Array.from(copies, copy => ({
                    copy: Number(copy.dataset.target),
                    pick: Number(copy.dataset.replacement),
                    ...(copy.hasAttribute('data-suggested') && {timing_upgrade: true}),
                    languages: languageCodes(copy),
                }));
            } else if (picked?.hasAttribute('data-mark')) edit.pick = 'no-lyrics';
            else if (picked) {
                edit.pick = Number(picked.dataset.version);
                edit.languages = languageCodes(panel.previousElementSibling);
            }
            if (picked?.matches('[data-suggested][data-word-upgrade]')) edit.word_upgrade = true;
            if (picked?.matches('[data-suggested][data-timed-upgrade]')) edit.require_timing = true;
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
            if (picked || edit.reject.length || edit.allow.length) changes.push(edit);
        }
        for (const group of chooser.querySelectorAll('[data-removals]')) {
            const buttons = Array.from(group.querySelectorAll('[data-remove-copy]'));
            const staged = buttons.filter(b => b.hasAttribute('data-staged'));
            // Keep a survivor. Removing a suggested duplicate's counterpart
            // withdraws the suggestion, so that swap is always available.
            for (const button of buttons) {
                button.disabled = staged.length === buttons.length - 1 && !staged.includes(button) &&
                    !group.querySelector(`[data-suggested][data-keeper="${button.dataset.removeCopy}"]`);
            }
            if (!staged.length) continue;
            const track = group.dataset.removals;
            const remove = staged.map(b => Number(b.dataset.removeCopy));
            const existing = changes.find(edit => edit.track === track);
            if (existing) existing.remove = remove;
            else changes.push({track, remove});
        }
        chooser.querySelector('#lyrics-changes').value = JSON.stringify(changes);
        chooser.querySelector('[data-apply]').hidden = !changes.length;
        const suggestions = chooser.querySelectorAll(':is([data-picked], [data-replacement])[data-suggested]').length;
        const removals = chooser.querySelectorAll('[data-remove-copy][data-staged]').length;
        chooser.querySelector('[data-counts]').textContent = [
            choices ? `${choices} chosen` : '',
            suggestions ? `${suggestions} suggested` : '',
            removals ? `${removals} removal${removals === 1 ? '' : 's'}` : '',
            !chooser.hasAttribute('data-interrupted') && chooser.querySelector('[data-check-copies]') ? 'Checking timing…' : '',
        ].filter(Boolean).join(' · ');
    }

    function update(chooser, changed) {
        for (const panel of changed ? [changed] : chooser.querySelectorAll('[data-lyric-panel]')) {
            renderNext(panel);
            show(panel);
        }
        collect(chooser);
    }

    // Only a fresh search can change the initial version. Leave the carousel
    // in its usual order, even if every version has been turned down.
    function restorePreferences(chooser) {
        numberRows(chooser);
        for (const panel of chooser.querySelectorAll('[data-lyric-panel]')) {
            const first = panel.querySelector('[data-suggested]') ||
                panel.querySelector('[data-version]:has([data-dont-suggest]:not(:checked))');
            if (first) show(panel, first);
        }
        update(chooser);
        previewNext(chooser);
    }

    document.addEventListener('toggle', event => {
        if (!event.target.matches('[data-fold="lyrics"][open]')) return;
        const chooser = event.target.querySelector('[data-lyrics-chooser]');
        if (chooser) previewNext(chooser);
    }, true);

    document.addEventListener('htmx:afterRequest', event => {
        const {target, elt, failed} = event.detail;
        if (failed && target?.matches('.lyrics-preview')) {
            const chooser = target.closest('[data-lyrics-chooser]');
            if (chooser) {
                chooser.setAttribute('data-interrupted', '');
                collect(chooser);
            }
        }
        // An unsuccessful Apply leaves the chooser open and re-enables previews.
        if (elt?.matches('[data-apply]')) previewNext(elt.closest('[data-lyrics-chooser]'));
    });

    document.addEventListener('htmx:afterSwap', event => {
        const target = event.detail.target;
        if (target.id === 'lyrics-finder') {
            document.querySelector('#lyrics-apply-error').textContent = '';
            // Cancel can shrink several screens of rows to a single line.
            // WebKit can focus Find lyrics without bringing it back into view.
            if (event.detail.requestConfig?.verb === 'get') {
                const find = target.querySelector('#lyrics-local button[type="submit"]');
                find?.focus({preventScroll: true});
                find?.scrollIntoView({block: 'nearest'});
            }
            const chooser = target.querySelector('[data-lyrics-chooser]:has([data-apply])');
            if (chooser) restorePreferences(chooser);
        }
        if (target.matches('.lyrics-preview')) {
            const chooser = target.closest('[data-lyrics-chooser]');
            if (!chooser?.isConnected) return;
            if (target.querySelector('[role="alert"]')) {
                chooser.setAttribute('data-interrupted', '');
                collect(chooser);
                return;
            }
            // One LRCLIB record may be offered on several tracks. Share the
            // words and digest, keeping each track's decisions independent.
            const id = target.closest('[data-version]').dataset.version;
            for (const row of chooser.querySelectorAll(`[data-version="${id}"]`)) {
                const preview = row.querySelector('.lyrics-preview');
                if (preview !== target) {
                    if (!preview?.querySelector('button[hx-post]')) continue;
                    preview.replaceChildren(...target.cloneNode(true).childNodes);
                }
                // A summary describes availability. The preview is what Apply writes.
                const timing = preview.querySelector('[data-preview-timing]').dataset.previewTiming;
                row.querySelector('[data-timing]').textContent = timing;
                const panel = row.closest('[data-lyric-panel]');
                const picked = chosen(row);
                checkUpgrade(panel, row);
                if (picked || row.hasAttribute('data-check-copies')) {
                    renderNext(panel);
                    show(panel);
                }
            }
            collect(chooser);
            if (!chooser.querySelector('.lyrics-preview [role="alert"]')) {
                chooser.removeAttribute('data-interrupted');
                previewNext(chooser);
            }
        }
    });

    document.addEventListener('change', event => {
        const input = event.target;
        if (input.matches('#lyrics-pick input[name="row"]')) {
            positionPicker(input);
            previewNext(input.closest('[data-lyrics-chooser]'));
        } else if (input.matches('[data-dont-suggest]')) {
            const chooser = input.closest('[data-lyrics-chooser]');
            const version = input.closest('[data-version]');
            const panel = input.closest('[data-lyric-panel]');
            if (input.checked) {
                if (version.hasAttribute('data-suggested')) clearPick(version);
                const track = panel.previousElementSibling;
                for (const copy of track.querySelectorAll('[data-replacement][data-suggested]')) {
                    if (selectedVersion(panel, copy) === version) reviewCopy(copy);
                }
                version.removeAttribute('data-check-copies');
            }
            update(chooser, panel);
            previewNext(chooser);
        }
    });

    document.addEventListener('click', event => {
        const button = event.target.closest('button');
        if (!button) return;
        if (button.matches('#album-lyrics [data-read]')) {
            const dialog = button.closest('#album-lyrics').querySelector('[data-lyrics-dialog]');
            dialog.querySelector('h3').textContent = button.closest('[data-title]').dataset.title;
            // The picker may have moved on since the user staged Next.
            const source = button.closest('[data-copy], [data-version], [data-next]');
            const credit = source.querySelector('[data-lyric-credit]');
            dialog.querySelector('[data-credit]').replaceChildren(credit.cloneNode(true));
            dialog.querySelector('[data-body]').textContent = button.querySelector('[data-full]').textContent;
            dialog.showModal();
            dialog.scrollTop = 0;
            return;
        }
        if (button.matches('#album-lyrics [data-step]')) {
            const panel = button.closest('[data-current], [data-lyric-panel]');
            const rows = versions(panel);
            const index = rows.findIndex(row => !row.inert);
            show(panel, rows[index + Number(button.dataset.step)]);
            if (button.disabled && event.detail === 0) panel.querySelector('[data-step]:enabled').focus();
            if (panel.matches('[data-lyric-panel]')) previewNext(panel.closest('[data-lyrics-chooser]'));
            return;
        }
        const chooser = button.closest('[data-lyrics-chooser]');
        if (!chooser) return;
        if (button.matches('[data-lyric-language]')) {
            const dialog = chooser.querySelector('[data-language-picker]');
            const group = button.querySelector('[data-languages]');
            const editable = group.hasAttribute('data-preserved') ? languageDefaults.get(group) : group;
            dialog.dataset.group = group.id;
            dialog.querySelector('[data-selected-languages]').replaceChildren();
            for (const pill of editable.querySelectorAll('[data-code]')) {
                addLanguage(dialog, pill.dataset.code, pill.textContent);
            }
            clearSearch(dialog);
            dialog.showModal();
            return;
        }
        if (button.matches('[data-language-option]')) {
            const dialog = button.closest('dialog');
            addLanguage(dialog, button.value, button.querySelector('span').textContent);
            clearSearch(dialog);
            return;
        }
        if (button.matches('[data-remove-language]')) {
            const dialog = button.closest('dialog');
            button.remove();
            if (!dialog.querySelector('[data-selected-languages] [data-code]')) addLanguage(dialog, 'und');
            dialog.querySelector('input').focus();
            return;
        }
        if (button.matches('[data-language-done]')) {
            finishLanguages(chooser, button.closest('dialog'));
            return;
        }
        if (button.matches('[data-remove-copy]')) {
            const group = button.closest('[data-removals]');
            const twin = group.querySelector(`[data-suggested][data-keeper="${button.dataset.removeCopy}"]`);
            if (twin) stageRemoval(twin, false);
            stageRemoval(button, !button.hasAttribute('data-staged'));
            const copy = button.closest('[data-target]');
            if (copy) {
                reviewCopy(copy);
                update(chooser, copy.closest('[data-lyric-row]').nextElementSibling);
            } else collect(chooser);
            return;
        }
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
            const copy = button.closest('[data-target]');
            const selected = copy ? selectedVersion(panel, copy) : panel.querySelector('[data-picked]');
            const radio = (copy || track).querySelector('input');
            if (button.matches('[data-next-preview]')) {
                // Use the same request, including its retry and in-flight state.
                radio.click();
                show(panel, selected);
                selected.querySelector('.lyrics-preview button').click();
                return;
            }
            if (copy) reviewCopy(copy);
            else clearPick(selected);
            radio.focus();
            update(chooser, panel);
            return;
        }
        if (button.matches('[data-choose]')) {
            const panel = button.closest('[data-lyric-panel]');
            const copy = activeCopy(panel);
            if (copy) {
                reviewCopy(copy);
                stageRemoval(copy.querySelector('[data-remove-copy]'), false);
                copy.dataset.replacement = visibleChoice(panel).dataset.version;
            } else {
                panel.querySelectorAll('[data-picked]').forEach(clearPick);
                visibleChoice(panel).setAttribute('data-picked', '');
            }
            update(chooser, panel);
        }
    });
})();
