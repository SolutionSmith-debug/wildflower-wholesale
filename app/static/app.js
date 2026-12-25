// Small helpers. Every page still works without them, except office sign-in, which needs a passkey.
"use strict";
document.documentElement.classList.add("js");

const dollars = (cents) =>
  "$" + (cents / 100).toLocaleString("en-US", { minimumFractionDigits: cents % 100 ? 2 : 0 });

function orderForm(form) {
  const counts = [...form.querySelectorAll("input[data-cents]")];
  const panels = [...form.querySelectorAll("[data-panel]")];
  const sizes = [...form.querySelectorAll("[data-size]")];
  const send = form.querySelector("[data-min]");
  const cases = (input) => Math.min(500, Math.max(0, parseInt(input.value, 10) || 0));

  function show(size) {
    for (const panel of panels) panel.hidden = panel.dataset.panel !== size;
    for (const button of sizes) button.setAttribute("aria-pressed", button.dataset.size === size);
  }

  // A guide only: the server works out the real price from its own list.
  function add() {
    let total = 0, cents = 0;
    for (const input of counts) {
      total += cases(input);
      cents += cases(input) * Number(input.dataset.cents);
    }
    form.querySelector("[data-total]").textContent =
      `${total} case${total === 1 ? "" : "s"}` + (total ? `, ${dollars(cents)}` : "");
    send.disabled = total < Number(send.dataset.min);
    for (const button of sizes) {
      const panel = panels.find((one) => one.dataset.panel === button.dataset.size);
      const inside = counts.filter((input) => panel.contains(input));
      const count = inside.reduce((sum, input) => sum + cases(input), 0);
      const pin = button.querySelector(".pin");
      pin.hidden = !count;
      pin.textContent = count;
    }
  }

  form.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (button?.dataset.size) show(button.dataset.size);
    if (button?.dataset.by) {
      const input = button.parentElement.querySelector("input");
      input.value = Math.min(500, Math.max(0, cases(input) + Number(button.dataset.by)));
      add();
    }
  });
  form.addEventListener("input", add);
  const first = sizes.find((button) => button.getAttribute("aria-pressed") === "true") ?? sizes[0];
  if (first) show(first.dataset.size);
  add();
}

// Passkeys: the browser wants bytes, the server sends base64url.
const bytes = (text) =>
  Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
const base64 = (buffer) =>
  btoa(String.fromCharCode(...new Uint8Array(buffer)))
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

async function post(path, body) {
  const reply = await fetch(path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const answer = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Error(answer.problem || "That didn’t work. Please try again.");
  return answer;
}

async function passkey(button) {
  const adding = "new" in button.dataset;
  const { key, options } = await post(`${button.dataset.passkey}/start`, {});
  options.challenge = bytes(options.challenge);
  if (options.user) options.user.id = bytes(options.user.id);
  for (const list of [options.allowCredentials, options.excludeCredentials])
    for (const item of list ?? []) item.id = bytes(item.id);
  const made = await navigator.credentials[adding ? "create" : "get"]({ publicKey: options });
  const response = {};
  for (const name of ["clientDataJSON", "attestationObject", "authenticatorData", "signature", "userHandle"])
    if (made.response[name]) response[name] = base64(made.response[name]);
  const credential = { id: made.id, rawId: base64(made.rawId), type: made.type, response };
  location.assign((await post(`${button.dataset.passkey}/finish`, { key, credential })).go);
}

function passkeyButton(button) {
  const problem = document.querySelector("[data-passkey-problem]");
  button.addEventListener("click", async () => {
    button.disabled = true;
    problem.hidden = true;
    try {
      await passkey(button);
    } catch (error) {
      const canceled = error.name === "NotAllowedError";
      problem.textContent = canceled ? "Canceled. Tap the button to try again." : error.message;
      problem.hidden = false;
      button.disabled = false;
    }
  });
}

document.querySelectorAll("[data-order]").forEach(orderForm);
document.querySelectorAll("[data-passkey]").forEach(passkeyButton);
document.querySelectorAll("[data-print]").forEach((button) =>
  button.addEventListener("click", () => window.print()));
document.querySelectorAll("[data-find]").forEach((input) =>
  input.addEventListener("input", () => {
    for (const row of document.querySelectorAll("[data-name]"))
      row.hidden = !row.dataset.name.includes(input.value.trim().toLowerCase());
  }));
document.querySelectorAll("[data-copy]").forEach((button) =>
  button.addEventListener("click", async () => {
    await navigator.clipboard.writeText(document.querySelector("[data-copy-from]").value);
    button.textContent = "Copied";
  }));
