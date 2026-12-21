// Switch between Create account and Login forms on the welcome page.
// The visible form fades/slides in (CSS) and the selected tab is highlighted.
function showForm(which) {
  ["signup", "login"].forEach(function (name) {
    const form = document.getElementById(name + "-form");
    const tab = document.getElementById("tab-" + name);
    const active = name === which;
    form.hidden = !active;
    if (tab) {
      tab.classList.toggle("tab-active", active);
      tab.setAttribute("aria-pressed", active ? "true" : "false");
    }
    if (active) {
      // Restart the entrance animation on every tab switch.
      form.classList.remove("auth-form-enter");
      void form.offsetWidth;
      form.classList.add("auth-form-enter");
    }
  });
}

// ---- Confirm before removing anything ----
// Every Remove form carries data-confirm="Remove <name> ...?" naming the
// exact room / tenant / payment. Cancelling the dialog stops the submit,
// so a wrong click can never delete anything by accident.
document.addEventListener("submit", function (event) {
  const form = event.target.closest("form[data-confirm]");
  if (form && !window.confirm(form.dataset.confirm)) {
    event.preventDefault();
  }
});

// Copy a reminder/receipt so the owner can paste it anywhere.
// This is the fallback when Send SMS cannot open an app
// (common on laptops with no SMS app configured), so it must
// work even where the Clipboard API is unavailable.
function copyMessage(elementId) {
  const text = document.getElementById(elementId).innerText;
  function fallbackCopy() {
    const area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (error) { ok = false; }
    area.remove();
    alert(ok ? "Message copied. Paste it into WhatsApp or SMS."
             : "Copy did not work here. Please select the message text "
               + "shown on the page and copy it manually.");
  }
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text)
      .then(() => alert("Message copied. Paste it into WhatsApp or SMS."))
      .catch(fallbackCopy);
  } else {
    fallbackCopy();
  }
}

// ---- Phone numbers: maximum 10 digits ----
// Tenant phone / WhatsApp fields accept digits only, maximum 10.
// A pasted +91 / 91 prefix and spaces are removed automatically.
function limitPhone10(input) {
  let digits = input.value.replace(/\D/g, "");
  if (digits.length > 10 && digits.startsWith("91")) digits = digits.slice(2);
  input.value = digits.slice(0, 10);
}
document.querySelectorAll("[data-phone10]").forEach(function (input) {
  limitPhone10(input);  // clean any pre-filled +91 value on page load
  input.addEventListener("input", function () { limitPhone10(input); });
});

// Create account / Login identifier: email ID OR phone number in one field.
// If the owner is typing a phone number (starts with a digit or +, no @),
// limit it to 10 digits and show a live counter. Email IDs are never
// truncated or changed.
document.querySelectorAll("[data-identifier]").forEach(function (input) {
  const label = input.closest("label");
  const hint = label ? label.querySelector("[data-identifier-hint]") : null;
  input.addEventListener("input", function () {
    const value = input.value.trim();
    const looksLikePhone = value !== "" && !value.includes("@")
      && /^[+\d]/.test(value);
    if (looksLikePhone) {
      limitPhone10(input);
      if (hint) {
        hint.textContent = "10-digit mobile number: "
          + input.value.length + "/10 digits";
      }
    } else if (hint) {
      hint.textContent = "Email ID, or 10-digit mobile number";
    }
  });
});

// ---- Payment history popup ----
// Open with the "Payment history" button. Close with the X button, the
// Close button, clicking the dark background (backdrop), or Escape.
// Event delegation is used so it also works for newly added tenants,
// including tenants with an empty payment history.
function openHistory(modal) {
  modal.hidden = false;
  document.body.style.overflow = "hidden";
  const closeButton = modal.querySelector("[data-close-history]");
  if (closeButton) closeButton.focus();
}

function closeHistory(modal) {
  modal.hidden = true;
  document.body.style.overflow = "";
}

document.addEventListener("click", function (event) {
  const opener = event.target.closest("[data-open-history]");
  if (opener) {
    const modal = document.getElementById(opener.dataset.openHistory);
    if (modal) openHistory(modal);
    return;
  }
  const closer = event.target.closest("[data-close-history]");
  if (closer) {
    const modal = closer.closest(".modal-backdrop");
    if (modal) closeHistory(modal);
    return;
  }
  // Backdrop click: only when the dark area itself is clicked,
  // not anything inside the popup card.
  if (event.target.classList.contains("modal-backdrop")) {
    closeHistory(event.target);
  }
});

document.addEventListener("keydown", function (event) {
  if (event.key !== "Escape") return;
  document.querySelectorAll(".modal-backdrop:not([hidden])").forEach(closeHistory);
});

document.addEventListener("click", function (event) {
  const confirmButton = event.target.closest("[data-confirm-click]");
  if (confirmButton && !window.confirm(confirmButton.dataset.confirmClick)) {
    event.preventDefault();
  }
});

// ---- "Same WhatsApp number as phone number" tick ----
// Ticked: the WhatsApp number field disappears and the phone number
// is used for WhatsApp. Unticked: the field appears for a different
// WhatsApp number (or blank for no WhatsApp).
function syncWhatsappField(checkbox) {
  const form = checkbox.closest("form");
  const field = form ? form.querySelector("[data-whatsapp-field]") : null;
  if (!field) return;
  field.hidden = checkbox.checked;
  const input = field.querySelector("input");
  if (input) input.disabled = checkbox.checked;
}
document.querySelectorAll("[data-same-whatsapp]").forEach(function (checkbox) {
  syncWhatsappField(checkbox);
  checkbox.addEventListener("change", function () {
    syncWhatsappField(checkbox);
  });
});

// ---- "Request documents on WhatsApp" in Add/Edit tenant ----
// Uses the number already entered in the same form: the phone number
// when "Same WhatsApp number" is ticked, otherwise the separate
// WhatsApp number. The button stays disabled until a valid 10-digit
// mobile number (starting 6-9) is entered; then it opens wa.me with
// a ready message asking for the Aadhaar copy + passport photo.
function syncRequestDocuments(button) {
  const form = button.closest("form");
  if (!form) return;
  const phone = form.querySelector('input[name="phone"]');
  const whatsapp = form.querySelector('input[name="whatsapp_phone"]');
  const same = form.querySelector("[data-same-whatsapp]");
  const nameInput = form.querySelector('input[name="name"]');
  let number = "";
  if (same && !same.checked) {
    number = whatsapp ? whatsapp.value.replace(/\D/g, "") : "";
  } else {
    number = phone ? phone.value.replace(/\D/g, "") : "";
  }
  if (number.length > 10 && number.startsWith("91")) number = number.slice(2);
  number = number.slice(0, 10);
  const valid = /^[6-9][0-9]{9}$/.test(number);
  if (!valid) {
    button.removeAttribute("href");
    button.setAttribute("aria-disabled", "true");
    button.classList.add("disabled");
    return;
  }
  const name = nameInput && nameInput.value.trim()
    ? nameInput.value.trim() : "";
  const pg = (button.dataset.pgName || "").trim();
  let message = button.dataset.message || "";
  message = message.replace("{name}", name).replace("{pg}", pg);
  message = message.replace(/\s+/g, " ").replace("Hi ,", "Hi,")
    .replace("from .", ".").trim();
  button.href = "https://wa.me/91" + number
    + "?text=" + encodeURIComponent(message);
  button.setAttribute("aria-disabled", "false");
  button.classList.remove("disabled");
}
document.querySelectorAll("[data-request-documents]").forEach(function (button) {
  const form = button.closest("form");
  syncRequestDocuments(button);
  if (!form) return;
  form.querySelectorAll('input[name="phone"], input[name="whatsapp_phone"], '
    + 'input[name="name"], [data-same-whatsapp]').forEach(function (input) {
    input.addEventListener("input", function () {
      syncRequestDocuments(button);
    });
    input.addEventListener("change", function () {
      syncRequestDocuments(button);
    });
  });
  button.addEventListener("click", function (event) {
    syncRequestDocuments(button);
    if (button.getAttribute("aria-disabled") === "true") {
      event.preventDefault();
    }
  });
});

// ---- Search Everything: live filtering ----
// Typing on the Search page fetches grouped JSON results from
// /search.json (account-scoped on the server) and re-renders them
// without a page reload. Results are built with textContent, never
// innerHTML, so tenant/staff names cannot inject markup. Without
// JavaScript the same form still works as a normal GET search.
(function () {
  const form = document.querySelector("[data-search-form]");
  const input = form ? form.querySelector("[data-search-input]") : null;
  const container = document.querySelector("[data-search-results]");
  if (!form || !input || !container || !window.fetch) return;

  let timer = null;
  let controller = null;
  let requestNumber = 0;

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function messageCard(title, hint) {
    const card = element("div", "card empty");
    if (title) card.appendChild(element("h2", "", title));
    if (hint) card.appendChild(element("p", "", hint));
    container.replaceChildren(card);
  }

  function render(data) {
    const query = (data.query || "").trim();
    if (!query) {
      messageCard("", form.dataset.searchStart || "");
      return;
    }
    if (!data.total) {
      messageCard(form.dataset.noResults || "",
                  form.dataset.noResultsHint || "");
      return;
    }
    const nodes = [];
    const countText = (form.dataset.resultsCount || "{count}")
      .replace("{count}", data.total);
    nodes.push(element("h2", "", countText));
    data.groups.forEach(function (group) {
      if (!group.count) return;
      const section = element("section", "card search-group");
      section.appendChild(element(
        "h2", "", group.icon + " " + group.label
        + " (" + group.count + ")"));
      const list = element("ul", "search-result-list");
      group.results.forEach(function (result) {
        const item = document.createElement("li");
        const link = element("a", "search-result");
        link.href = result.url;
        link.appendChild(element(
          "span", "search-result-icon", result.icon));
        const text = element("span", "search-result-text");
        text.appendChild(element("strong", "", result.title));
        text.appendChild(element("small", "", result.subtitle));
        link.appendChild(text);
        link.appendChild(element(
          "span", "search-open",
          (form.dataset.openLabel || "Open") + " ›"));
        item.appendChild(link);
        list.appendChild(item);
      });
      section.appendChild(list);
      nodes.push(section);
    });
    container.replaceChildren.apply(container, nodes);
  }

  function runSearch() {
    const query = input.value.trim();
    const currentRequest = ++requestNumber;
    if (controller) controller.abort();
    controller = window.AbortController ? new AbortController() : null;
    const url = form.dataset.searchJson + "?q="
      + encodeURIComponent(query);
    fetch(url, controller ? { signal: controller.signal } : {})
      .then(function (response) {
        if (!response.ok) throw new Error("Search failed");
        return response.json();
      })
      .then(function (data) {
        if (currentRequest !== requestNumber) return;
        render(data);
        const pageUrl = query
          ? form.action + "?q=" + encodeURIComponent(query)
          : form.action;
        window.history.replaceState(null, "", pageUrl);
      })
      .catch(function (error) {
        if (error && error.name === "AbortError") return;
        // Keep the server-rendered results if live search fails;
        // pressing Search still does a normal full-page search.
      });
  }

  input.addEventListener("input", function () {
    window.clearTimeout(timer);
    timer = window.setTimeout(runSearch, 180);
  });
})();

// ---- Tenant documents: choosing a file counts immediately ----
// As soon as Aadhaar Card / Passport Photo is chosen, show a clear
// tick + file name. The chosen file stays in the same input and is
// submitted when the tenant is saved; no separate Add click exists.
// Files over 20 MB are rejected here with a clear message, and the
// server checks the same 20 MB limit again on save.
document.querySelectorAll("[data-document-input]").forEach(function (input) {
  const label = input.closest("label");
  const status = label ? label.querySelector("[data-document-status]") : null;
  if (!status) return;
  const initialStatus = status.textContent;
  input.addEventListener("change", function () {
    const file = input.files && input.files[0];
    status.classList.remove("document-selected", "document-error");
    if (!file) {
      status.textContent = initialStatus;
      return;
    }
    const maxBytes = Number(input.dataset.maxBytes || 20971520);
    const documentLabel = input.dataset.documentLabel || "";
    if (file.size > maxBytes) {
      status.textContent = "✗ " + (input.dataset.tooLargeMessage || "")
        .replace("{label}", documentLabel);
      status.classList.add("document-error");
      input.value = "";
      return;
    }
    status.textContent = (input.dataset.selectedMessage || "")
      .replace("{label}", documentLabel)
      .replace("{name}", file.name);
    status.classList.add("document-selected");
  });
});

// ---- Room rent per person auto-fills tenant rent ----
// Choosing a room fills Monthly rent with that room's rent per
// person/bed (owner can still edit it after). Add-tenant form also
// fills on load from the selected/first room; edit forms only fill
// when the room is changed, keeping a custom rent untouched.
document.querySelectorAll("[data-room-rent-select]").forEach(function (select) {
  function fillRent() {
    const form = select.closest("form");
    const rentInput = form
      ? form.querySelector("[data-room-rent-input]") : null;
    const option = select.options[select.selectedIndex];
    if (rentInput && option && option.dataset.rentPerPerson) {
      rentInput.value = option.dataset.rentPerPerson;
    }
  }
  select.addEventListener("change", fillRent);
  if (select.hasAttribute("data-autofill-rent")) fillRent();
});
