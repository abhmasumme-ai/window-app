const TOKEN_KEY = "cricketPanelAdminToken";
let adminToken = sessionStorage.getItem(TOKEN_KEY) || "";
let currentAdminId = null;

const $ = id => document.getElementById(id);

function setError(id, message) {
  const element = $(id);
  if (element) element.textContent = message || "";
}

function toast(message, type = "success") {
  const container = $("toastContainer");
  if (!container) return;

  const item = document.createElement("div");
  item.className = `toast ${type === "error" ? "error" : ""}`;
  item.textContent = message;
  container.append(item);

  requestAnimationFrame(() => item.classList.add("show"));

  setTimeout(() => {
    item.classList.remove("show");
    setTimeout(() => item.remove(), 260);
  }, 3200);
}

async function api(path, options = {}) {
  const headers = Object.assign({}, options.headers || {});
  if (adminToken) headers.Authorization = `Bearer ${adminToken}`;

  const response = await fetch(path, Object.assign({}, options, { headers }));

  let body = {};
  try {
    body = await response.json();
  } catch {
    body = {};
  }

  if (!response.ok) {
    const error = new Error(body.detail || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }

  return body;
}

function showAdminView(show) {
  $("loginView").hidden = show;
  $("adminView").hidden = !show;

  const url = show ? "/admin#dashboard" : "/admin";
  if (window.location.pathname + window.location.hash !== url) {
    history.pushState({ view: show ? "dashboard" : "login" }, "", url);
  }
}

async function login(event) {
  event.preventDefault();
  setError("loginError", "");

  const button = event.currentTarget.querySelector("button[type='submit']");
  button.disabled = true;

  try {
    const response = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        identifier: $("identifier").value.trim(),
        password: $("password").value,
      }),
    });

    const rawBody = await response.text();
    let body = {};

    try {
      body = rawBody ? JSON.parse(rawBody) : {};
    } catch {
      throw new Error(
        `Login endpoint returned non-JSON (${response.status} ${response.statusText || ""}). ` +
        "The relay server may be stale or unavailable."
      );
    }

    if (!response.ok) throw new Error(body.detail || "Login failed");

    adminToken = body.access_token;
    sessionStorage.setItem(TOKEN_KEY, adminToken);

    await loadAdmin();
    toast("Logged in successfully");
  } catch (error) {
    adminToken = "";
    sessionStorage.removeItem(TOKEN_KEY);
    setError("loginError", error.message);
  } finally {
    button.disabled = false;
  }
}

async function logout() {
  if (adminToken) {
    try {
      await api("/api/auth/logout", { method: "POST" });
    } catch {
      // Clear the browser session even if the server session already expired.
    }
  }

  adminToken = "";
  currentAdminId = null;
  sessionStorage.removeItem(TOKEN_KEY);

  showAdminView(false);
  $("password").value = "";
  toast("Logged out");
}

function setStat(id, value) {
  $(id).textContent = value === null || value === undefined ? "—" : String(value);
}

function renderStats(database) {
  setStat("databaseName", database.database_name);
  setStat("databaseSize", database.database_size);
  setStat("userCount", database.users);
  setStat("activeSessions", database.active_sessions);
  setStat("adminCount", database.admins);
  setStat("disabledCount", database.disabled_users);
}

function makeButton(text, className, handler) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = text;
  button.className = `button ${className}`;
  button.addEventListener("click", handler);
  return button;
}

function makeStatus(value) {
  const badge = document.createElement("span");
  badge.className = `status-badge${value ? "" : " off"}`;
  badge.textContent = value ? "Yes" : "No";
  return badge;
}

function renderUsers(users) {
  const table = $("usersTable");
  table.replaceChildren();

  if (!users.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 8;
    cell.textContent = "No users found.";
    row.append(cell);
    table.append(row);
    return;
  }

  for (const user of users) {
    const row = document.createElement("tr");

    const userCell = document.createElement("td");
    userCell.className = "user-cell";
    const name = document.createElement("strong");
    name.textContent = user.username;
    const email = document.createElement("span");
    email.textContent = user.email;
    userCell.append(name, email);

    const roleCell = document.createElement("td");
    const role = document.createElement("select");
    role.innerHTML = '<option value="user">User</option><option value="admin">Admin</option>';
    role.value = user.role;
    roleCell.append(role);

    const approvedCell = document.createElement("td");
    const approved = document.createElement("input");
    approved.type = "checkbox";
    approved.checked = user.approved;
    approvedCell.append(approved);

    const disabledCell = document.createElement("td");
    const disabled = document.createElement("input");
    disabled.type = "checkbox";
    disabled.checked = user.disabled;
    disabledCell.append(disabled);

    const sessionsCell = document.createElement("td");
    sessionsCell.append(makeStatus(user.active_sessions > 0));
    sessionsCell.append(document.createTextNode(` ${user.active_sessions}`));

    const deviceCell = document.createElement("td");
    deviceCell.className = "device-mac";
    deviceCell.textContent = user.device_mac || "Not registered";

    const createdCell = document.createElement("td");
    createdCell.textContent = new Date(user.created_at).toLocaleString();

    const actionsCell = document.createElement("td");
    actionsCell.className = "row-actions";

    const save = makeButton("Save", "secondary", async () => {
      try {
        await api(`/api/admin/users/${user.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            role: role.value,
            approved: approved.checked,
            disabled: disabled.checked,
          }),
        });
        toast("User updated");
        await loadAdmin();
      } catch (error) {
        setError("adminError", error.message);
        toast(error.message, "error");
      }
    });

    const reset = makeButton("Password", "secondary", () => openPasswordDialog(user));
    const resetDevice = makeButton("Reset device", "secondary", async () => {
      if (!window.confirm(
        `Reset the registered device for ${user.username}? This will revoke all active sessions.`
      )) return;

      try {
        const result = await api(`/api/admin/users/${user.id}/device/reset`, {
          method: "POST",
        });
        toast(`Device reset; ${result.revoked} session(s) revoked`);
        await loadAdmin();
      } catch (error) {
        setError("adminError", error.message);
        toast(error.message, "error");
      }
    });
    resetDevice.disabled = !user.device_mac;

    const revoke = makeButton("Revoke sessions", "secondary", async () => {
      if (user.id === currentAdminId) return;
      try {
        await api(`/api/admin/users/${user.id}/revoke-sessions`, { method: "POST" });
        toast("Sessions revoked");
        await loadAdmin();
      } catch (error) {
        setError("adminError", error.message);
        toast(error.message, "error");
      }
    });

    const remove = makeButton("Delete", "danger", async () => {
      if (user.id === currentAdminId) return;
      if (!window.confirm(`Delete ${user.username}? This cannot be undone.`)) return;

      try {
        await api(`/api/admin/users/${user.id}`, { method: "DELETE" });
        toast("User deleted");
        await loadAdmin();
      } catch (error) {
        setError("adminError", error.message);
        toast(error.message, "error");
      }
    });

    if (user.id === currentAdminId) {
      revoke.disabled = true;
      remove.disabled = true;
    }

    actionsCell.append(save, reset, resetDevice, revoke, remove);
    row.append(
      userCell, roleCell, approvedCell, disabledCell, sessionsCell,
      deviceCell, createdCell, actionsCell,
    );
    table.append(row);
  }
}

async function loadAdmin() {
  setError("adminError", "");

  try {
    const status = await api("/api/admin/status");
    currentAdminId = status.user.id;
    $("adminIdentity").textContent = `${status.user.username} (${status.user.role})`;

    renderStats(status.database);

    const [users, tokenSettings] = await Promise.all([
      api("/api/admin/users"),
      api("/api/admin/settings/entity-push-token"),
    ]);
    renderUsers(users.users);
    const tokenStatus = $("entityPushTokenStatus");
    tokenStatus.textContent = tokenSettings.configured ? "Configured" : "Not configured";
    tokenStatus.classList.toggle("off", !tokenSettings.configured);

    showAdminView(true);
  } catch (error) {
    if (error.status === 401 || error.status === 403) {
      await logout();
    } else {
      setError("adminError", error.message);
      toast(error.message, "error");
    }
    throw error;
  }
}

async function saveEntityPushToken(event) {
  event.preventDefault();
  setError("entityPushTokenError", "");

  const button = event.currentTarget.querySelector("button[type='submit']");
  button.disabled = true;
  try {
    await api("/api/admin/settings/entity-push-token", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: $("entityPushToken").value }),
    });

    $("entityPushTokenForm").reset();
    $("entityPushTokenStatus").textContent = "Configured";
    $("entityPushTokenStatus").classList.remove("off");
    toast("Token saved. Desktop users must log out and back in to use it.");
  } catch (error) {
    setError("entityPushTokenError", error.message);
    toast(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function createUser(event) {
  event.preventDefault();
  setError("createError", "");

  try {
    await api("/api/admin/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: $("newUsername").value.trim(),
        email: $("newEmail").value.trim(),
        password: $("newPassword").value,
        role: $("newRole").value,
        approved: $("newApproved").checked,
        disabled: $("newDisabled").checked,
      }),
    });

    $("createDialog").close();
    event.currentTarget.reset();
    toast("User created");
    await loadAdmin();
  } catch (error) {
    setError("createError", error.message);
    toast(error.message, "error");
  }
}

function openPasswordDialog(user) {
  $("passwordUserId").value = String(user.id);
  $("passwordUserName").textContent = `Reset password for ${user.username}`;
  $("resetPassword").value = "";
  setError("passwordError", "");
  $("passwordDialog").showModal();
}

async function resetPassword(event) {
  event.preventDefault();
  setError("passwordError", "");

  try {
    await api(`/api/admin/users/${$("passwordUserId").value}/password`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: $("resetPassword").value }),
    });

    $("passwordDialog").close();
    toast("Password reset successful");
  } catch (error) {
    setError("passwordError", error.message);
    toast(error.message, "error");
  }
}

document.addEventListener("DOMContentLoaded", () => {
  $("loginForm").addEventListener("submit", login);
  $("logoutButton").addEventListener("click", logout);

  $("refreshButton").addEventListener("click", () => {
    loadAdmin().catch(() => {});
  });

  $("createUserButton").addEventListener("click", () => {
    $("createUserForm").reset();
    setError("createError", "");
    $("createDialog").showModal();
  });

  $("createUserForm").addEventListener("submit", createUser);
  $("passwordForm").addEventListener("submit", resetPassword);
  $("entityPushTokenForm").addEventListener("submit", saveEntityPushToken);

  document.querySelectorAll("[data-close-dialog]").forEach(button => {
    button.addEventListener("click", () => {
      $(button.dataset.closeDialog).close();
    });
  });

  window.addEventListener("popstate", () => {
    if (window.location.hash === "#dashboard" && adminToken) {
      loadAdmin().catch(() => logout());
    } else {
      showAdminView(false);
    }
  });

  if (adminToken) {
    loadAdmin().catch(() => logout());
  } else {
    showAdminView(false);
  }
});