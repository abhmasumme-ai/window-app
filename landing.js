const form = document.getElementById("signupForm");
const submit = document.getElementById("signupButton");
const message = document.getElementById("signupMessage");
const downloadLink = document.getElementById("downloadLink");
const downloadStatus = document.getElementById("downloadStatus");
let installerAvailable = false;

function setMessage(text, type = "") {
  message.textContent = text || "";
  message.className = "message" + (type ? " " + type : "");
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  setMessage("");

  const username = document.getElementById("username").value.trim();
  const email = document.getElementById("email").value.trim();
  const password = document.getElementById("password").value;
  const confirmPassword = document.getElementById("confirmPassword").value;

  if (!form.checkValidity()) {
    form.reportValidity();
    return;
  }

  if (password !== confirmPassword) {
    setMessage("The two passwords do not match.", "error");
    return;
  }

  submit.disabled = true;
  submit.textContent = "CREATING ACCOUNT…";

  try {
    const response = await fetch("/api/auth/signup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, email, password }),
    });

    const result = await response.json().catch(() => ({}));

    if (!response.ok) {
      throw new Error(result.detail || `HTTP ${response.status}`);
    }

    setMessage(
      "Account created. You can now log in to the app with these credentials.",
      "success"
    );
    form.reset();
  } catch (error) {
    setMessage(error.message || "Signup could not be completed.", "error");
  } finally {
    submit.disabled = false;
    submit.textContent = "SIGN UP";
  }
});

// Installer availability check
fetch("/api/app/download-info")
  .then((response) => {
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
  })
  .then((result) => {
    if (result.available) {
      installerAvailable = true;
      downloadLink.setAttribute("aria-disabled", "false");
      downloadLink.removeAttribute("tabindex");
      const sizeMb = result.size_bytes
        ? ` (${(result.size_bytes / (1024 * 1024)).toFixed(1)} MB)`
        : "";
      downloadStatus.textContent = `Windows installer is ready to download${sizeMb}.`;
      downloadStatus.classList.add("success");
    } else {
      installerAvailable = false;
      downloadStatus.textContent = "Installer has not been uploaded to the server yet.";
      downloadStatus.classList.add("error");
    }
  })
  .catch(() => {
    downloadStatus.textContent = "Could not check installer availability.";
    downloadStatus.classList.add("error");
  });

downloadLink.addEventListener("click", (event) => {
  if (!installerAvailable) {
    event.preventDefault();
    downloadStatus.textContent = "Installer is not available yet.";
    downloadStatus.className = "message error";
  } else {
    downloadStatus.textContent = "Download started.";
    downloadStatus.className = "message success";
  }
});