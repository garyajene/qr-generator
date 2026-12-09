(async () => {
  const fragment = window.location.hash.slice(1);
  window.history.replaceState(null, "", window.location.pathname);

  try {
    const token = decodeURIComponent(fragment);
    if (!token) throw new Error("Missing token");
    const response = await fetch(window.location.pathname, {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({token}),
    });
    const result = await response.json();
    if (!response.ok || !result.ok) throw new Error("Invalid owner link");
    window.location.replace(result.redirect);
  } catch {
    document.getElementById("status").textContent = "This owner link is not available.";
  }
})();
