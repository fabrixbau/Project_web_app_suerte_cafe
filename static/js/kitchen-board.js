(() => {
    const board = document.querySelector("#kitchen-board");
    if (!board) return;
    const hiddenDialog = document.querySelector("#kitchen-hidden-dialog");
    const hiddenDialogList = hiddenDialog?.querySelector("[data-hidden-dialog-list]");
    const hiddenDialogContext = hiddenDialog?.querySelector("[data-hidden-dialog-context]");
    // La palomita vive en el servidor (OrderItem.kitchen_checked_at), así que todos los
    // dispositivos ven lo mismo: se palomea en uno y, a los 7 s de esa hora, se oculta en todos.
    const hideDelayMs = 7000;
    // Cambios propios que todavía no confirma el servidor: se respetan sobre lo que llegue
    // en la actualización automática para que la palomita no "parpadee".
    const pendingWrites = new Map();
    let writeVersion = 0;
    let clockOffset = Number(board.dataset.serverNow || 0) ? Number(board.dataset.serverNow) - Date.now() : 0;
    let visibilityTimer = null;
    let activeHiddenTicketKey = null;
    let busy = false;

    // Antes el ocultado se guardaba sólo en este navegador; se limpia ese dato viejo.
    try { window.localStorage.removeItem("suerte-cafe:kitchen-hidden-items:v1"); } catch (_) { /* sin almacenamiento */ }

    const serverNow = () => Date.now() + clockOffset;
    const syncClock = (serverTime) => { if (Number(serverTime)) clockOffset = Number(serverTime) - Date.now(); };

    function checkedAt(row) {
        const key = row.dataset.kitchenItemKey;
        if (pendingWrites.has(key)) return pendingWrites.get(key).checkedAt;
        return Number(row.dataset.checkedAt) || null;
    }

    function isHidden(row) {
        const checked = checkedAt(row);
        return checked !== null && serverNow() >= checked + hideDelayMs;
    }

    function isCounting(row) {
        return checkedAt(row) !== null && !isHidden(row);
    }

    function rowForKey(key) {
        return board.querySelector(`[data-kitchen-item-key="${CSS.escape(key)}"]`);
    }

    function hiddenRowsForTicket(ticketKey) {
        const ticket = board.querySelector(`[data-kitchen-ticket][data-ticket-key="${CSS.escape(ticketKey)}"]`);
        if (!ticket) return [];
        return [...ticket.querySelectorAll("[data-kitchen-item-key]")].filter(isHidden);
    }

    function renderHiddenDialog() {
        if (!hiddenDialog?.open || !hiddenDialogList || !activeHiddenTicketKey) return;
        const ticket = board.querySelector(`[data-kitchen-ticket][data-ticket-key="${CSS.escape(activeHiddenTicketKey)}"]`);
        const rows = hiddenRowsForTicket(activeHiddenTicketKey);
        hiddenDialogList.innerHTML = "";
        if (!ticket || !rows.length) {
            hiddenDialog.close();
            activeHiddenTicketKey = null;
            return;
        }
        hiddenDialogContext.textContent = `${ticket.dataset.ticketLabel} · ${ticket.dataset.stationLabel}`;
        rows.forEach((row) => {
            const restoredRow = document.createElement("article");
            restoredRow.className = "kitchen-hidden-row";
            restoredRow.dataset.restoreItemKey = row.dataset.kitchenItemKey;
            const quantity = row.querySelector(":scope > b").cloneNode(true);
            const information = row.querySelector(":scope > div").cloneNode(true);
            const restoreButton = document.createElement("button");
            restoreButton.type = "button";
            restoreButton.className = "kitchen-item-restore";
            restoreButton.dataset.restoreKitchenItem = row.dataset.kitchenItemKey;
            restoreButton.setAttribute("aria-label", "Regresar este producto a la comanda");
            restoreButton.title = "Regresar a la comanda";
            const restoreIcon = document.createElement("span");
            restoreIcon.setAttribute("aria-hidden", "true");
            restoreIcon.textContent = "↩";
            restoreButton.appendChild(restoreIcon);
            restoredRow.append(quantity, information, restoreButton);
            hiddenDialogList.appendChild(restoredRow);
        });
    }

    function applyItemVisibility() {
        window.clearTimeout(visibilityTimer);
        let nextChangeIn = null;
        board.querySelectorAll("[data-kitchen-item-key]").forEach((row) => {
            row.hidden = isHidden(row);
            const counting = isCounting(row);
            const check = row.querySelector("[data-kitchen-item-check]");
            check?.classList.toggle("is-counting", counting);
            check?.setAttribute("aria-pressed", counting ? "true" : "false");
            if (counting) {
                const remaining = checkedAt(row) + hideDelayMs - serverNow();
                nextChangeIn = nextChangeIn === null ? remaining : Math.min(nextChangeIn, remaining);
            }
        });
        board.querySelectorAll("[data-kitchen-ticket]").forEach((ticket) => {
            const count = hiddenRowsForTicket(ticket.dataset.ticketKey).length;
            const button = ticket.querySelector("[data-hidden-items-open]");
            if (!button) return;
            button.classList.toggle("has-hidden-items", count > 0);
            button.querySelector("[data-hidden-count]").textContent = count;
            button.setAttribute("aria-label", count
                ? `Ver ${count} producto${count === 1 ? "" : "s"} oculto${count === 1 ? "" : "s"}`
                : "No hay productos ocultos");
        });
        renderHiddenDialog();
        // Oculta el producto justo cuando se cumplen los 7 s, sin esperar a la siguiente actualización.
        if (nextChangeIn !== null) visibilityTimer = window.setTimeout(applyItemVisibility, Math.max(nextChangeIn, 0) + 50);
    }

    function csrfToken() {
        return document.cookie.split(";").map((item) => item.trim()).find((item) => item.startsWith("csrftoken="))?.split("=").slice(1).join("=") || "";
    }

    async function setItemChecked(key, checked) {
        const row = rowForKey(key);
        if (!row?.dataset.checkUrl) return;
        const write = {checkedAt: checked ? serverNow() : null};
        pendingWrites.set(key, write);
        writeVersion += 1;
        applyItemVisibility();
        try {
            const response = await fetch(row.dataset.checkUrl, {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-CSRFToken": decodeURIComponent(csrfToken()), "X-Requested-With": "XMLHttpRequest"},
                body: JSON.stringify({checked}),
            });
            const payload = await response.json();
            if (!response.ok || !payload.success) throw new Error(payload.error || "No se pudo guardar.");
            syncClock(payload.server_now);
            const currentRow = rowForKey(key);
            if (currentRow) currentRow.dataset.checkedAt = payload.checked_at || "";
        } catch (_) {
            rowForKey(key)?.classList.add("has-error");
        } finally {
            // Sólo se libera si no hubo otro toque más reciente sobre el mismo producto.
            if (pendingWrites.get(key) === write) pendingWrites.delete(key);
            writeVersion += 1;
            applyItemVisibility();
        }
    }

    async function refreshBoard() {
        if (busy || document.hidden) return;
        const versionAtStart = writeVersion;
        try {
            const filter = new URLSearchParams(window.location.search).get("filter") || "two_players";
            const response = await fetch(`${board.dataset.liveUrl}?filter=${encodeURIComponent(filter)}`, {headers: {"X-Requested-With": "XMLHttpRequest"}});
            if (!response.ok) return;
            const payload = await response.json();
            // Si se palomeó algo mientras viajaba esta respuesta, viene con datos viejos: se descarta.
            if (versionAtStart !== writeVersion) return;
            syncClock(payload.server_now);
            if (payload.html !== board.innerHTML) board.innerHTML = payload.html;
            applyItemVisibility();
        } catch (_) { /* El siguiente ciclo vuelve a intentarlo. */ }
    }

    board.addEventListener("click", async (event) => {
        const checkButton = event.target.closest("[data-kitchen-item-check]");
        if (checkButton) {
            const row = checkButton.closest("[data-kitchen-item-key]");
            if (!row) return;
            setItemChecked(row.dataset.kitchenItemKey, !isCounting(row));
            return;
        }

        const hiddenListButton = event.target.closest("[data-hidden-items-open]");
        if (hiddenListButton) {
            const ticket = hiddenListButton.closest("[data-kitchen-ticket]");
            if (!ticket || !hiddenRowsForTicket(ticket.dataset.ticketKey).length || !hiddenDialog) return;
            activeHiddenTicketKey = ticket.dataset.ticketKey;
            hiddenDialog.showModal();
            renderHiddenDialog();
            return;
        }

        const button = event.target.closest("[data-bar-status-url]");
        if (!button || busy) return;
        busy = true;
        button.disabled = true;
        button.textContent = "Actualizando…";
        try {
            const response = await fetch(button.dataset.barStatusUrl, {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-CSRFToken": decodeURIComponent(csrfToken()), "X-Requested-With": "XMLHttpRequest"},
                body: JSON.stringify({
                    bar: button.dataset.station,
                    status: button.dataset.nextStatus,
                    order_ids: (button.dataset.barOrderIds || "").split(",").filter(Boolean),
                }),
            });
            const payload = await response.json();
            if (!response.ok || !payload.success) throw new Error(payload.error || "No fue posible actualizar la barra.");
            busy = false;
            await refreshBoard();
        } catch (error) {
            button.disabled = false;
            button.textContent = "Intentar nuevamente";
            button.closest("[data-kitchen-ticket]")?.classList.add("has-error");
        } finally {
            busy = false;
        }
    });

    hiddenDialog?.querySelector("[data-hidden-dialog-close]")?.addEventListener("click", () => hiddenDialog.close());
    hiddenDialog?.addEventListener("click", (event) => {
        if (event.target === hiddenDialog) hiddenDialog.close();
    });
    hiddenDialogList?.addEventListener("click", (event) => {
        const button = event.target.closest("[data-restore-kitchen-item]");
        if (!button) return;
        button.classList.add("is-restoring");
        button.disabled = true;
        window.setTimeout(() => setItemChecked(button.dataset.restoreKitchenItem, false), 160);
    });
    hiddenDialog?.addEventListener("close", () => { activeHiddenTicketKey = null; });

    applyItemVisibility();
    window.setInterval(refreshBoard, 2000);
})();
