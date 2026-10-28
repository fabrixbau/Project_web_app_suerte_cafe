/* Rentas de juegos de mesa: los botones − / + guardan al instante (sin recargar ni tocar
el pedido en captura) y actualizan el contador del día. Escrito sin funciones modernas para
que también funcione en los iPad con iOS 9. */
(function () {
  var widgets = document.querySelectorAll("[data-game-rental]");
  function actionButton(element, widget) {
    while (element && element !== widget) {
      if (element.getAttribute && element.getAttribute("data-game-rental-action")) return element;
      element = element.parentNode;
    }
    return null;
  }
  Array.prototype.forEach.call(widgets, function (widget) {
    var countNode = widget.querySelector("[data-game-rental-count]");
    var totalNode = widget.querySelector("[data-game-rental-total]");
    var removeButton = widget.querySelector('[data-game-rental-action="remove"]');
    var sent = 0;
    var applied = 0;
    function render(data) {
      countNode.textContent = String(data.count);
      totalNode.textContent = data.total;
      removeButton.disabled = !data.count;
      widget.className = widget.className.replace(/\s*is-bumped/g, "");
      void widget.offsetWidth;
      widget.className += " is-bumped";
    }
    widget.addEventListener("click", function (event) {
      var button = actionButton(event.target, widget);
      if (!button || button.disabled) return;
      var action = button.getAttribute("data-game-rental-action");
      var url = widget.getAttribute(action === "add" ? "data-add-url" : "data-remove-url");
      var request = new XMLHttpRequest();
      var sequence = ++sent;
      request.open("POST", url, true);
      request.setRequestHeader("X-CSRFToken", widget.getAttribute("data-csrf"));
      request.setRequestHeader("X-Requested-With", "XMLHttpRequest");
      request.onload = function () {
        var data;
        try {
          data = JSON.parse(request.responseText);
        } catch (error) {
          return;
        }
        // Con toques rápidos sólo se pinta la respuesta más reciente.
        if (sequence < applied || typeof data.count !== "number") return;
        applied = sequence;
        render(data);
      };
      request.send();
    });
  });
})();
