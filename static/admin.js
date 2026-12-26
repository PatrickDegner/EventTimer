const csrfToken = document.getElementById("csrf-token").value;
const guildId = document.body.dataset.guildId;
const eventGrid = document.getElementById("events");
const eventDialog = document.getElementById("event-dialog");
const eventForm = document.getElementById("event-form");
const eventFormNotice = document.getElementById("event-form-notice");
const botSettingsForm = document.getElementById("bot-settings-form");
const botSettingsDialog = document.getElementById("bot-settings-dialog");
const botCommandChannel = document.getElementById("bot-command-channel");
const botOutputLanguage = document.getElementById("bot-output-language");
const managerRoleList = document.getElementById("manager-roles");
const publicTimerButton = document.getElementById("toggle-public-timers");
const publicTimerStatus = document.getElementById("public-timer-status");
const publicTimerError = document.getElementById("public-timer-error");
const accessUserForm = document.getElementById("access-user-form");
const accessUserIdInput = document.getElementById("access-user-id");
const accessUserNameInput = document.getElementById("access-user-name");
const accessUserList = document.getElementById("access-user-list");
const imageDialog = document.getElementById("image-dialog");
const fullEventImage = document.getElementById("full-event-image");
const notice = document.getElementById("notice");
const mentionSelect = document.getElementById("mention-select");
const mentionValueInput = document.getElementById("mention-value");
const eventDateInput = document.getElementById("event-date");
const eventDatePicker = document.getElementById("event-date-picker");
const eventTimeInput = eventForm.elements.namedItem("time");
const eventTimeField = document.getElementById("time-field");
const imageUploadInput = document.getElementById("image-upload");
const imageSelect = document.getElementById("image-select");
const deleteImageButton = document.getElementById("delete-image");
const imageDeleteStatus = document.getElementById("image-delete-status");
const imageClipboardStatus = document.getElementById("image-clipboard-status");
const backupUploadInput = document.getElementById("backup-upload");
const timezoneOptions = document.getElementById("timezone-options");
const i18n = window.adminI18n;
let events = [];
let images = [];
let roles = [];
let timezones = [];
let channels = [];
let botSettings = null;
let accessUsers = [];
let pastedImage = null;
let deletingImage = false;
let publicTimersEnabled = null;
let publicTimerBusy = false;
let publicTimerLoadId = 0;

document.getElementById("public-timer-url").textContent =
  new URL(`/api/v1/guilds/${encodeURIComponent(guildId)}/timers`, window.location.origin).href;

async function api(url, options = {}) {
  const headers = new Headers(options.headers || {});
  headers.set("X-CSRF-Token", csrfToken);
  headers.set("X-Guild-ID", guildId);
  const response = await fetch(url, { ...options, headers });
  if (response.status === 401) {
    window.location.assign("/login");
    throw new Error(i18n.t("error.sessionExpired"));
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(data.error
      ? i18n.translateServerMessage(data.error)
      : i18n.t("error.requestFailed"));
  }
  return data;
}

document.getElementById("server-selector").addEventListener("change", (event) => {
  const url = new URL("/", window.location.origin);
  url.searchParams.set("guild_id", event.target.value);
  window.location.assign(url);
});

function showNotice(message, isError = false) {
  notice.textContent = i18n.translateServerMessage(message);
  notice.classList.toggle("error", isError);
  notice.hidden = !message;
  if (message) window.scrollTo({ top: 0, behavior: "smooth" });
}

function showEventFormNotice(message) {
  eventFormNotice.textContent = message;
  eventFormNotice.hidden = !message;
  if (message) eventFormNotice.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

function clearPastedImage() {
  pastedImage = null;
  imageClipboardStatus.textContent = "";
  imageClipboardStatus.hidden = true;
}

function formatNext(timestamp) {
  if (!timestamp) return i18n.t("status.noUpcoming");
  return new Date(timestamp * 1000).toLocaleString(i18n.locale, {
    weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"
  });
}

function formatEventDate(date) {
  const parsed = new Date(`${date}T00:00:00`);
  if (Number.isNaN(parsed.getTime())) return date;
  return parsed.toLocaleDateString(i18n.locale, {
    year: "numeric", month: "short", day: "numeric"
  });
}

function makeElement(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function renderEvents() {
  eventGrid.replaceChildren();
  document.getElementById("event-count").textContent = String(events.length);
  document.getElementById("empty-state").hidden = events.length !== 0;
  const orderedEvents = [...events].sort((left, right) => {
    const leftNext = Number.isFinite(left.next_timestamp) ? left.next_timestamp : Number.POSITIVE_INFINITY;
    const rightNext = Number.isFinite(right.next_timestamp) ? right.next_timestamp : Number.POSITIVE_INFINITY;
    return leftNext - rightNext || left.name.localeCompare(right.name, i18n.locale);
  });
  const next = orderedEvents.find((event) => Number.isFinite(event.next_timestamp));
  document.getElementById("next-event").textContent = next
    ? `${next.name} · ${formatNext(next.next_timestamp)}`
    : i18n.t("status.noUpcoming");

  for (const event of orderedEvents) {
    const card = makeElement("article", "event-card");
    card.dataset.id = event.id;

    if (event.image_url) {
      const imageButton = makeElement("button", "event-image-button");
      imageButton.type = "button";
      imageButton.setAttribute("aria-label", i18n.t("image.open", { name: event.name }));
      imageButton.addEventListener("click", () => {
        fullEventImage.src = event.image_url;
        fullEventImage.alt = event.name;
        imageDialog.showModal();
      });
      const image = makeElement("img", "event-image");
      image.src = event.image_url;
      image.alt = event.name;
      image.loading = "lazy";
      image.onerror = () => {
        image.removeAttribute("src");
        image.classList.add("event-image-placeholder");
        image.alt = i18n.t("image.noPreview");
      };
      imageButton.append(image);
      card.append(imageButton);
    } else {
      const placeholder = makeElement("div", "event-image event-image-placeholder", "◇");
      placeholder.setAttribute("aria-label", i18n.t("image.noPreview"));
      card.append(placeholder);
    }

    const content = makeElement("div", "event-card-content");
    const top = makeElement("div", "event-card-top");
    top.append(makeElement("h3", "", event.name));
    top.append(makeElement(
      "span",
      `event-kind${event.is_one_time ? " once" : ""}`,
      i18n.t(event.is_one_time ? "event.once" : "event.recurring")
    ));
    content.append(top);

    const details = makeElement("div", "event-details");
    const dateText = event.is_one_time
      ? i18n.t("event.onDate", { date: formatEventDate(event.date) })
      : event.schedule;
    details.append(makeElement("span", "", dateText));
    details.append(makeElement(
      "span",
      "",
      `${event.time}${event.timezone ? ` · ${event.timezone}` : ""} · ${i18n.t(event.alert_enabled === false ? "event.alertDisabled" : "event.alertDetail", { minutes: event.alert_seconds / 60 })}`
    ));
    details.append(makeElement(
      "span",
      "event-next",
      i18n.t("event.next", { date: formatNext(event.next_timestamp) })
    ));
    content.append(details);

    const actions = makeElement("div", "event-actions");
    const edit = makeElement("button", "edit-button", i18n.t("dialog.edit"));
    edit.type = "button";
    edit.addEventListener("click", () => openEditor(event));
    const duplicate = makeElement("button", "edit-button", i18n.t("event.duplicate"));
    duplicate.type = "button";
    duplicate.addEventListener("click", () => openEditor(event, true));
    actions.append(edit, duplicate);
    if (!event.is_one_time && Number.isFinite(event.next_timestamp)) {
      const skip = makeElement("button", "edit-button skip-action", i18n.t("event.skip"));
      skip.type = "button";
      skip.setAttribute("aria-label", `${i18n.t("event.skip")}: ${event.name}`);
      skip.addEventListener("click", () => skipEvent(event, skip));
      actions.append(skip);
    }
    const remove = makeElement("button", "edit-button danger-action", i18n.t("event.deleteQuick"));
    remove.type = "button";
    remove.setAttribute("aria-label", `${i18n.t("event.delete")}: ${event.name}`);
    remove.addEventListener("click", () => deleteEvent(event));
    actions.append(remove);
    content.append(actions);
    card.append(content);
    eventGrid.append(card);
  }
}

async function loadEvents() {
  showNotice("");
  try {
    [events, images] = await Promise.all([
      api("/api/events"),
      api("/api/images")
    ]);
    if (!timezones.length) {
      try {
        timezones = await api("/api/timezones");
        renderTimezoneOptions();
      } catch (error) {
        timezones = [];
        renderTimezoneOptions();
        showNotice(`${i18n.t("form.timezoneSuggestionsUnavailable")} ${error.message}`, true);
      }
    }
    try {
      roles = await api("/api/roles");
    } catch (error) {
      roles = [];
      showNotice(`${i18n.t("mention.rolesUnavailable")} ${error.message}`, true);
    }
    try {
      [botSettings, channels] = await Promise.all([
        api("/api/settings"),
        api("/api/channels")
      ]);
      renderBotSettings();
    } catch (error) {
      showNotice(error.message, true);
    }
    if (accessUserList) {
      try {
        const accessUserResponse = await api("/api/access-users");
        accessUsers = accessUserResponse.users;
        renderAccessUsers();
      } catch (error) {
        showNotice(error.message, true);
      }
    }
    renderImageOptions();
    renderMentionOptions(mentionValueInput.value);
    setMentionValue(mentionValueInput.value);
    renderEvents();
  } catch (error) {
    showNotice(error.message, true);
  }
}

function renderTimezoneOptions() {
  timezoneOptions.replaceChildren();
  for (const timezone of timezones) {
    const option = makeElement("option");
    option.value = timezone;
    timezoneOptions.append(option);
  }
}

function renderBotSettings() {
  if (!botSettings) return;

  botOutputLanguage.value = botSettings.bot_language || "en";
  botCommandChannel.replaceChildren();
  const placeholder = makeElement(
    "option",
    "",
    channels.length ? i18n.t("settings.chooseChannel") : i18n.t("settings.noChannels")
  );
  placeholder.value = "";
  botCommandChannel.append(placeholder);

  for (const channel of channels) {
    const option = makeElement("option", "", channel.category
      ? `#${channel.category} / #${channel.name}`
      : `#${channel.name}`);
    option.value = channel.id;
    botCommandChannel.append(option);
  }

  const configuredChannelId = botSettings.boss_command_channel_id || "";
  if (configuredChannelId && !channels.some((channel) => channel.id === configuredChannelId)) {
    const unavailable = makeElement(
      "option",
      "",
      i18n.t("settings.unavailableChannel", { id: configuredChannelId })
    );
    unavailable.value = configuredChannelId;
    unavailable.disabled = true;
    botCommandChannel.append(unavailable);
  }
  botCommandChannel.value = configuredChannelId;

  managerRoleList.replaceChildren();
  const selectedRoleIds = new Set(botSettings.allowed_boss_manager_role_ids || []);
  if (!roles.length) {
    managerRoleList.append(makeElement("div", "role-list-empty", i18n.t("settings.noRoles")));
    return;
  }

  for (const role of roles) {
    const label = makeElement("label", "role-option");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = role.id;
    checkbox.checked = selectedRoleIds.has(role.id);
    label.append(checkbox, makeElement("span", "", role.name));
    managerRoleList.append(label);
  }
}

function renderPublicTimerSettings() {
  publicTimerButton.disabled = publicTimerBusy || publicTimersEnabled === null;
  publicTimerButton.textContent = i18n.t(publicTimersEnabled ? "publicTimers.disable" : "publicTimers.enable");
  publicTimerStatus.textContent = i18n.t(publicTimersEnabled === null
    ? publicTimerError.hidden ? "publicTimers.loading" : "publicTimers.unavailable"
    : publicTimersEnabled ? "publicTimers.enabled" : "publicTimers.disabled");
}

async function loadPublicTimerSettings() {
  if (publicTimerBusy) return;
  const loadId = ++publicTimerLoadId;
  publicTimersEnabled = null;
  publicTimerError.hidden = true;
  renderPublicTimerSettings();
  try {
    const settings = await api("/api/public-timers");
    if (loadId !== publicTimerLoadId) return;
    publicTimersEnabled = settings.enabled;
  } catch (error) {
    if (loadId !== publicTimerLoadId) return;
    publicTimerError.textContent = error.message;
    publicTimerError.hidden = false;
  }
  renderPublicTimerSettings();
}

function renderAccessUsers() {
  if (!accessUserList) return;
  accessUserList.replaceChildren();
  if (!accessUsers.length) {
    accessUserList.append(makeElement("div", "access-user-empty", i18n.t("accessUsers.empty")));
    return;
  }

  for (const user of accessUsers) {
    const row = makeElement("div", "access-user-item");
    const label = makeElement("span", "", user.name
      ? `${user.name} (${user.id})`
      : user.id);
    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.value = user.name;
    nameInput.placeholder = user.id;
    nameInput.maxLength = 80;
    nameInput.setAttribute("aria-label", i18n.t("accessUsers.label"));
    const saveButton = makeElement("button", "button quiet", i18n.t("accessUsers.saveLabel"));
    saveButton.type = "button";
    saveButton.addEventListener("click", async () => {
      await saveAccessUsers(accessUsers.map((entry) => entry.id === user.id
        ? { ...entry, name: nameInput.value.trim() }
        : entry));
    });
    const removeButton = makeElement("button", "button quiet", i18n.t("accessUsers.remove"));
    removeButton.type = "button";
    removeButton.addEventListener("click", async () => {
      await saveAccessUsers(accessUsers.filter((entry) => entry.id !== user.id));
    });
    row.append(label, nameInput, saveButton, removeButton);
    accessUserList.append(row);
  }
}

async function saveAccessUsers(users) {
  try {
    const result = await api("/api/access-users", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ users })
    });
    accessUsers = result.users;
    renderAccessUsers();
    showNotice(i18n.t("accessUsers.saved"));
    return true;
  } catch (error) {
    showNotice(error.message, true);
    return false;
  }
}

function renderImageOptions(selectedPath = "") {
  imageSelect.replaceChildren();
  const empty = makeElement("option", "", i18n.t("image.select"));
  empty.value = "";
  imageSelect.append(empty);
  for (const image of images) {
    const option = makeElement("option", "", image.name);
    option.value = image.path;
    imageSelect.append(option);
  }
  imageSelect.value = selectedPath;
  updateImageDeleteButton();
}

function updateImageDeleteButton() {
  deleteImageButton.disabled = deletingImage || !imageSelect.value;
}

function renderMentionOptions(selectedMention = "") {
  mentionSelect.replaceChildren();

  const placeholder = makeElement("option", "", i18n.t("mention.select"));
  placeholder.value = "";
  mentionSelect.append(placeholder);

  const here = makeElement("option", "", i18n.t("mention.here"));
  here.value = "@here";
  mentionSelect.append(here);

  const everyone = makeElement("option", "", i18n.t("mention.everyone"));
  everyone.value = "@everyone";
  mentionSelect.append(everyone);

  if (roles.length) {
    const roleGroup = makeElement("optgroup");
    roleGroup.label = i18n.t("mention.serverRoles");
    for (const role of roles) {
      const option = makeElement("option", "", `@${role.name}`);
      option.value = `<@&${role.id}>`;
      roleGroup.append(option);
    }
    mentionSelect.append(roleGroup);
  }

  if (selectedMention && !Array.from(mentionSelect.options).some((option) => option.value === selectedMention)) {
    const unavailable = makeElement("option", "", i18n.t("mention.savedUnavailable", { mention: selectedMention }));
    unavailable.value = selectedMention;
    mentionSelect.append(unavailable);
  }

  mentionSelect.value = selectedMention;
}

function setMentionValue(value) {
  const hasOption = Array.from(mentionSelect.options).some((option) => option.value === value && value);
  const selectedMention = hasOption ? value : "@here";
  mentionSelect.value = selectedMention;
  mentionValueInput.value = selectedMention;
}

function currentMentionValue() {
  return mentionSelect.value || "@here";
}

function isRelativeEventDuration(value) {
  const prefix = "(?:(?:in|after|within|nach|через|спустя)\\s+|в\\s+течение\\s+)?";
  const approximation = "(?:(?:about|around|approximately|ca\\.?|etwa|ungefähr|примерно|около|приблизительно)\\s+)?";
  const units = "(?:weeks?|wks?|w|wochen?|н(?:ед(?:еля|ели|ель|елю)?)?|days?|d|tage?n?|дн?|день|дня|дней|дни|hours?|hrs?|h|stunden?|std|ч|час|часа|часов|часу|часам|minutes?|mins?|m|minuten?|м|мин|минута|минуты|минут|минуту|seconds?|secs?|s|sek|sekunden?|с|сек|секунда|секунды|секунд|секунду)";
  return new RegExp(`^\\s*${prefix}${approximation}\\d+(?:[.,]\\d+)?\\s*${units}\\.?(?!\\p{L})`, "iu").test(value);
}

function toggleEventType() {
  const oneTime = eventForm.elements.namedItem("is_one_time").checked;
  const relativeDuration = oneTime && isRelativeEventDuration(eventDateInput.value);
  document.getElementById("schedule-field").hidden = oneTime;
  document.getElementById("date-field").hidden = !oneTime;
  eventForm.elements.namedItem("schedule").required = !oneTime;
  eventDateInput.required = oneTime;
  eventTimeField.hidden = relativeDuration;
  eventTimeInput.required = !relativeDuration;
}

function syncDatePicker() {
  const date = eventDateInput.value.trim();
  const localDate = date.match(/^(\d{1,2})[./](\d{1,2})[./](\d{4})$/);
  const isoDate = localDate
    ? `${localDate[3]}-${localDate[2].padStart(2, "0")}-${localDate[1].padStart(2, "0")}`
    : date;
  eventDatePicker.value = /^\d{4}-\d{2}-\d{2}$/.test(isoDate) ? isoDate : "";
}

function openEditor(event = null, duplicate = false) {
  eventForm.reset();
  clearPastedImage();
  imageDeleteStatus.hidden = true;
  showEventFormNotice("");
  eventForm.elements.namedItem("id").value = event && !duplicate ? event.id : "";
  eventForm.elements.namedItem("name").value = event ? event.name : "";
  eventForm.elements.namedItem("is_one_time").checked = Boolean(event && event.is_one_time);
  eventForm.elements.namedItem("schedule").value = event ? (event.schedule || "") : "daily";
  eventForm.elements.namedItem("date").value = event ? (event.date || "") : "";
  syncDatePicker();
  eventForm.elements.namedItem("time").value = event ? (event.time || "20:00") : "20:00";
  eventForm.elements.namedItem("timezone").value = event ? (event.timezone || "") : "";
  eventForm.elements.namedItem("alert_seconds").value = String(event ? (event.alert_seconds || 300) : 300);
  eventForm.elements.namedItem("alert_enabled").checked = event ? event.alert_enabled !== false : true;
  renderMentionOptions(event ? (event.alert_mention || "@here") : "@here");
  setMentionValue(event ? (event.alert_mention || "@here") : "@here");
  eventForm.elements.namedItem("extra_informations").value = event ? (event.extra_informations || "") : "";
  eventForm.elements.namedItem("image_upload").value = "";
  const dialogTitle = document.getElementById("dialog-title");
  dialogTitle.dataset.i18n = duplicate ? "dialog.duplicate" : event ? "dialog.edit" : "dialog.new";
  dialogTitle.textContent = i18n.t(dialogTitle.dataset.i18n);
  const saveButton = document.getElementById("save-event");
  saveButton.dataset.i18n = duplicate ? "dialog.createCopy" : event ? "dialog.saveChanges" : "dialog.save";
  saveButton.textContent = i18n.t(saveButton.dataset.i18n);
  document.getElementById("delete-event").hidden = !event || duplicate;
  renderImageOptions(event ? event.image : "");
  toggleEventType();
  eventDialog.showModal();
}

eventForm.elements.namedItem("is_one_time").addEventListener("change", toggleEventType);
eventDateInput.addEventListener("input", () => {
  syncDatePicker();
  toggleEventType();
});
eventDatePicker.addEventListener("change", () => {
  eventDateInput.value = eventDatePicker.value;
  toggleEventType();
});
imageUploadInput.addEventListener("change", clearPastedImage);
imageSelect.addEventListener("change", () => {
  clearPastedImage();
  imageDeleteStatus.hidden = true;
  showEventFormNotice("");
  updateImageDeleteButton();
});
deleteImageButton.addEventListener("click", async () => {
  const image = images.find((item) => item.path === imageSelect.value);
  if (!image || !window.confirm(i18n.t("image.confirmDelete", { name: image.name }))) return;
  deletingImage = true;
  updateImageDeleteButton();
  imageDeleteStatus.hidden = true;
  showEventFormNotice("");
  try {
    await api("/api/images", {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: image.path })
    });
    images = images.filter((item) => item.path !== image.path);
    const selectedPath = imageSelect.value === image.path ? "" : imageSelect.value;
    renderImageOptions(selectedPath);
    imageDeleteStatus.textContent = i18n.t("image.deleted", { name: image.name });
    imageDeleteStatus.hidden = false;
  } catch (error) {
    showEventFormNotice(error.message);
  } finally {
    deletingImage = false;
    updateImageDeleteButton();
  }
});
eventDialog.addEventListener("paste", (event) => {
  const imageItem = Array.from(event.clipboardData?.items || [])
    .find((item) => item.kind === "file" && item.type.startsWith("image/"));
  const clipboardFile = imageItem?.getAsFile();
  if (!clipboardFile) return;

  event.preventDefault();
  clearPastedImage();
  const extensionByType = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp"
  };
  if (!extensionByType[clipboardFile.type]) {
    showEventFormNotice(i18n.t("server.imageType"));
    return;
  }
  if (clipboardFile.size > 10 * 1024 * 1024) {
    showEventFormNotice(i18n.t("server.fileTooLarge"));
    return;
  }

  const fileName = clipboardFile.name || `clipboard-image${extensionByType[clipboardFile.type]}`;
  pastedImage = new File([clipboardFile], fileName, { type: clipboardFile.type });
  imageUploadInput.value = "";
  imageSelect.value = "";
  updateImageDeleteButton();
  imageClipboardStatus.textContent = i18n.t("form.imageClipboardPasted", { filename: fileName });
  imageClipboardStatus.hidden = false;
  showEventFormNotice("");
});
mentionSelect.addEventListener("change", (event) => {
  mentionValueInput.value = event.target.value || "@here";
});
document.getElementById("new-event").addEventListener("click", () => openEditor());
document.getElementById("open-bot-settings").addEventListener("click", () => {
  botSettingsDialog.showModal();
  loadPublicTimerSettings();
});
document.getElementById("close-bot-settings").addEventListener("click", () => botSettingsDialog.close());
publicTimerButton.addEventListener("click", async () => {
  const enabled = !publicTimersEnabled;
  if (enabled && !window.confirm(i18n.t("publicTimers.confirmEnable"))) return;
  publicTimerBusy = true;
  publicTimerError.hidden = true;
  renderPublicTimerSettings();
  try {
    const settings = await api("/api/public-timers", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled })
    });
    publicTimersEnabled = settings.enabled;
  } catch (error) {
    publicTimerError.textContent = error.message;
    publicTimerError.hidden = false;
  } finally {
    publicTimerBusy = false;
    renderPublicTimerSettings();
  }
});
botSettingsDialog.addEventListener("click", (event) => {
  if (event.target === botSettingsDialog) botSettingsDialog.close();
});
document.querySelectorAll("[data-create]").forEach((button) => button.addEventListener("click", () => openEditor()));
document.getElementById("refresh-events").addEventListener("click", loadEvents);
document.getElementById("download-backup").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const response = await fetch("/api/backup", {
      headers: { "X-CSRF-Token": csrfToken, "X-Guild-ID": guildId }
    });
    if (response.status === 401) {
      window.location.assign("/login");
      throw new Error(i18n.t("error.sessionExpired"));
    }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.error
        ? i18n.translateServerMessage(data.error)
        : i18n.t("error.requestFailed"));
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "raven-timer-backup.zip";
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    showNotice(i18n.t("backup.downloaded"));
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    button.disabled = false;
  }
});
document.getElementById("restore-backup").addEventListener("click", () => backupUploadInput.click());
backupUploadInput.addEventListener("change", async () => {
  const file = backupUploadInput.files[0];
  if (!file) return;
  if (file.size > 100 * 1024 * 1024) {
    showNotice(i18n.t("server.backupTooLarge"), true);
    backupUploadInput.value = "";
    return;
  }
  if (!window.confirm(i18n.t("backup.confirmRestore"))) {
    backupUploadInput.value = "";
    return;
  }

  const button = document.getElementById("restore-backup");
  button.disabled = true;
  try {
    const formData = new FormData();
    formData.set("backup", file);
    await api("/api/backup", { method: "POST", body: formData });
    await loadEvents();
    showNotice(i18n.t("backup.restored"));
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    button.disabled = false;
    backupUploadInput.value = "";
  }
});
document.getElementById("close-dialog").addEventListener("click", () => eventDialog.close());
document.getElementById("cancel-dialog").addEventListener("click", () => eventDialog.close());
document.getElementById("close-image-dialog").addEventListener("click", () => imageDialog.close());
imageDialog.addEventListener("click", (event) => {
  if (event.target === imageDialog) imageDialog.close();
});
imageDialog.addEventListener("cancel", (event) => {
  event.preventDefault();
  imageDialog.close();
});
imageDialog.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.preventDefault();
    imageDialog.close();
  }
});
imageDialog.addEventListener("close", () => {
  fullEventImage.removeAttribute("src");
});
window.addEventListener("admin-language-change", () => {
  renderEvents();
  renderImageOptions(imageSelect.value);
  renderMentionOptions(mentionValueInput.value);
  setMentionValue(mentionValueInput.value);
  renderBotSettings();
  renderPublicTimerSettings();
});

botSettingsForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = document.getElementById("save-bot-settings");
  button.disabled = true;
  const roleIds = Array.from(managerRoleList.querySelectorAll("input:checked"))
    .map((checkbox) => checkbox.value);
  try {
    await api("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        boss_command_channel_id: botCommandChannel.value,
        allowed_boss_manager_role_ids: roleIds,
        bot_language: botOutputLanguage.value
      })
    });
    botSettingsDialog.close();
    await loadEvents();
    showNotice(i18n.t("settings.saved"));
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    button.disabled = false;
  }
});

if (accessUserForm) {
  accessUserForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const userId = accessUserIdInput.value.trim();
    const userName = accessUserNameInput.value.trim();
    if (!userId || accessUsers.some((user) => user.id === userId)) return;
    if (await saveAccessUsers([...accessUsers, { id: userId, name: userName }])) {
      accessUserIdInput.value = "";
      accessUserNameInput.value = "";
    }
  });
}

eventForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = document.getElementById("save-event");
  button.disabled = true;
  try {
    mentionValueInput.value = currentMentionValue();
    const formData = new FormData(eventForm);
    formData.set("alert_enabled", eventForm.elements.namedItem("alert_enabled").checked ? "true" : "false");
    if (pastedImage) {
      formData.set("image_upload", pastedImage, pastedImage.name);
    }
    const saved = await api("/api/events", { method: "POST", body: formData });
    eventDialog.close();
    showNotice(i18n.t("notice.saved", { name: saved.name }));
    await loadEvents();
  } catch (error) {
    showEventFormNotice(error.message);
  } finally {
    button.disabled = false;
  }
});

async function deleteEvent(event, closeDialog = false) {
  if (!event || !window.confirm(i18n.t("confirm.delete", { name: event.name }))) return;
  try {
    await api(`/api/events/${encodeURIComponent(event.id)}`, { method: "DELETE" });
    if (closeDialog) eventDialog.close();
    showNotice(i18n.t("notice.deleted", { name: event.name }));
    await loadEvents();
  } catch (error) {
    if (closeDialog) showEventFormNotice(error.message);
    else showNotice(error.message, true);
  }
}

async function skipEvent(event, button) {
  if (!event || !window.confirm(i18n.t("confirm.skip", { name: event.name }))) return;
  button.disabled = true;
  try {
    const result = await api(`/api/events/${encodeURIComponent(event.id)}/skip`, { method: "POST" });
    events = events.map((item) => item.id === event.id ? result.event : item);
    renderEvents();
    showNotice(i18n.t("notice.skipped", {
      name: event.name,
      next: formatNext(result.next_timestamp)
    }));
  } catch (error) {
    showNotice(error.message, true);
  } finally {
    button.disabled = false;
  }
}

document.getElementById("delete-event").addEventListener("click", async () => {
  const eventId = eventForm.elements.namedItem("id").value;
  const event = events.find((item) => item.id === eventId);
  await deleteEvent(event, true);
});

loadEvents();
