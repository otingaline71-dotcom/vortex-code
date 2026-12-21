"use strict";

const form = document.querySelector("#registration-form");
const platform = document.querySelector("#platform");
const contact = document.querySelector("#contact");
const email = document.querySelector("#email");
const label = document.querySelector("#contact-label");
const result = document.querySelector("#result");
const button = document.querySelector("#submit-button");

function updateContactHint() {
  const isWhatsApp = platform.value === "whatsapp";
  label.textContent = isWhatsApp ? "Номер WhatsApp" : "Telegram username";
  contact.placeholder = isWhatsApp ? "+14155552671" : "@username";
  contact.inputMode = isWhatsApp ? "tel" : "text";
  contact.maxLength = isWhatsApp ? 24 : 40;
}

platform.addEventListener("change", updateContactHint);
updateContactHint();

email.addEventListener("input", () => {
  if (result.classList.contains("error") && email.value.trim()) {
    result.textContent = "";
    result.classList.remove("error");
  }
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  result.textContent = "";
  result.classList.remove("error");
  button.disabled = true;
  button.textContent = "Отправляю…";

  try {
    const response = await fetch("/register", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8" },
      body: new URLSearchParams(new FormData(form)),
      credentials: "same-origin",
    });
    const payload = await response.json();
    result.textContent = payload.message || "Не удалось отправить форму.";
    if (!response.ok) result.classList.add("error");
    if (response.status === 201) form.reset();
  } catch {
    result.textContent = "Сервер недоступен. Попробуй позже.";
    result.classList.add("error");
  } finally {
    button.disabled = false;
    button.textContent = "Отправить контакт";
    updateContactHint();
  }
});
