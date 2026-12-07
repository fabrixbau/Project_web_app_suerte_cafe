// Stock por piezas en Nuevo pedido / Editar pedido: muestra cuántas quedan en cada tarjeta
// y un aviso grande cuando se toma la última pieza o se vende sin stock. Nunca bloquea la
// venta: el servidor también guarda el movimiento y deja el aviso después de cobrar.
(() => {
    const cards = [...document.querySelectorAll(".product-card[data-stock-available][data-product-id]")];
    if (!cards.length) return;

    const products = new Map();
    cards.forEach((card) => {
        const id = card.dataset.productId;
        if (!products.has(id)) {
            products.set(id, {
                name: card.dataset.name || "Este producto",
                available: Number(card.dataset.stockAvailable) || 0,
                low: Number(card.dataset.stockLow) || 0,
                cards: [],
                warned: false,
            });
        }
        products.get(id).cards.push(card);
    });

    let dialog = null;
    function showAlert(title, message) {
        if (!dialog) {
            dialog = document.createElement("dialog");
            dialog.className = "stock-alert-dialog";
            dialog.setAttribute("role", "alertdialog");
            dialog.innerHTML = '<div class="stock-alert-icon" aria-hidden="true">⚠</div><h2 data-stock-alert-title></h2><p data-stock-alert-message></p><button type="button" data-stock-alert-close>Entendido</button>';
            dialog.querySelector("[data-stock-alert-close]").addEventListener("click", () => dialog.close());
            document.body.appendChild(dialog);
        }
        dialog.querySelector("[data-stock-alert-title]").textContent = title;
        dialog.querySelector("[data-stock-alert-message]").textContent = message;
        if (!dialog.open) dialog.showModal();
        dialog.querySelector("[data-stock-alert-close]").focus();
    }

    function requestedQuantity(card) {
        const total = card.querySelector("[data-product-total-quantity]");
        const value = total ? total.textContent : card.querySelector(".quantity-input")?.value;
        return Math.max(0, Number.parseInt(value, 10) || 0);
    }

    function update(allowAlerts) {
        products.forEach((product) => {
            const requested = product.cards.reduce((sum, card) => sum + requestedQuantity(card), 0);
            const remaining = product.available - requested;
            const state = remaining <= 0 ? "is-out" : remaining <= product.low ? "is-low" : "is-ok";
            const label = remaining < 0 ? `Sin stock (${remaining})` : remaining === 0 ? "Sin stock" : `Quedan ${remaining}`;
            product.cards.forEach((card) => {
                const badge = card.querySelector("[data-stock-badge]");
                if (!badge) return;
                badge.hidden = false;
                badge.textContent = label;
                badge.classList.remove("is-out", "is-low", "is-ok");
                badge.classList.add(state);
            });

            const reachedEnd = requested > 0 && remaining <= 0;
            if (reachedEnd && !product.warned && allowAlerts) {
                showAlert(
                    remaining === 0 ? `Última pieza de ${product.name}` : `${product.name}: sin stock`,
                    remaining === 0
                        ? "Con esta comanda ya no quedan piezas en stock."
                        : `Ya no hay piezas en stock (faltan ${-remaining}). Puedes cerrar la venta, pero avisa para reponer.`,
                );
            }
            product.warned = reachedEnd;
        });
    }

    let scheduled = false;
    function scheduleUpdate() {
        if (scheduled) return;
        scheduled = true;
        // Espera a que los demás scripts terminen de actualizar las cantidades.
        window.setTimeout(() => {
            scheduled = false;
            update(true);
        }, 0);
    }

    document.addEventListener("click", scheduleUpdate, true);
    document.addEventListener("input", scheduleUpdate, true);
    document.addEventListener("change", scheduleUpdate, true);
    document.addEventListener("base-order-summary-rendered", scheduleUpdate);
    // Al cargar (p. ej. tras un error del formulario) sólo se pintan las etiquetas, sin aviso.
    update(false);
})();
