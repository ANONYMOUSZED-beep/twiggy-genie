const $ = (id) => document.getElementById(id);
let token = sessionStorage.token,
  profile,
  busy = false,
  voice = false,
  mode,
  tracking,
  controller;
const conversation = crypto.randomUUID();
const say = (s) => {
  if (voice && window.speechSynthesis)
    speechSynthesis.speak(new SpeechSynthesisUtterance(s));
};
function element(tag, text, cls = "") {
  const n = document.createElement(tag);
  n.className = cls;
  n.textContent = text;
  return n;
}
function append(node) {
  $("welcome").hidden = true;
  $("messages").append(node);
  scrollEnd();
  return node;
}
function scrollEnd() {
  $("messages").scrollTop = $("messages").scrollHeight;
}
function bubble(text, cls = "") {
  return append(element("div", text, "bubble " + cls));
}
async function api(path, body, method = body ? "POST" : "GET", signal) {
  const res = await fetch("/api/" + path, {
    method,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: "Bearer " + token } : {}),
    },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok) {
    if (res.status === 401 && path !== "login") {
      sessionStorage.clear();
      location.reload();
    }
    const why = await res.json().catch(() => ({}));
    throw Error(
      typeof why.detail === "string"
        ? why.detail
        : "Check your details and try again.",
    );
  }
  return path === "chat" || path.startsWith("events/") ? res : res.json();
}
async function readLines(res, consume) {
  const stream = res.body.pipeThrough(new TextDecoderStream());
  let rest = "";
  for await (const chunk of stream) {
    const parts = (rest + chunk).split("\n");
    rest = parts.pop();
    for (const line of parts)
      if (line.trim()) consume(JSON.parse(line.replace(/^data: /, "")));
  }
}
function showAccount(action) {
  mode = action;
  $("auth").disabled = mode === "edit";
  $("profile").disabled = mode === "login";
  $("title").textContent = $("save").textContent = {
    edit: "Save preferences",
    login: "Sign in",
    signup: "Create account",
  }[mode];
  $("toggle").hidden = mode === "edit";
  $("toggle").style.display = mode === "edit" ? "none" : "block";
  $("toggle").textContent =
    mode === "login" ? "Create a new account" : "Already registered? Sign in";
  $("error").textContent = "";
  const fields = $("details").elements;
  for (const key of ["budget", "city", "diet", "allergens", "address"])
    fields[key].value = profile[key];
  fields.address.value ||= "City centre";
  fields.lat.value = profile.delivery_location?.lat ?? "";
  fields.lng.value = profile.delivery_location?.lng ?? "";
  $("modal").showModal();
}
$("details").onsubmit = async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target));
  $("save").disabled = true;
  try {
    if (mode !== "login") {
      data.allergens = data.allergens
        .split(",")
        .map((x) => x.trim())
        .filter(Boolean);
      data.budget = Number(data.budget);
      if (!!data.lat !== !!data.lng)
        throw Error("Enter both coordinates or leave both blank.");
      data.delivery_location = data.lat
        ? { lat: +data.lat, lng: +data.lng }
        : null;
      delete data.lat;
      delete data.lng;
    }
    if (mode === "edit") await api("me", data, "PUT");
    else {
      const result = await api(mode, data);
      sessionStorage.token = result.token;
      sessionStorage.member = "yes";
    }
    location.reload();
  } catch (e) {
    $("error").textContent = e.message;
  } finally {
    $("save").disabled = false;
  }
};
$("toggle").onclick = () => showAccount(mode === "login" ? "signup" : "login");
document.querySelector(".dismiss").onclick = () => $("modal").close();
$("account").onclick = async () => {
  if (!sessionStorage.member) return showAccount("login");
  await api("logout", {});
  sessionStorage.clear();
  location.reload();
};
$("edit").onclick = $("city").onclick = () => showAccount("edit");
$("bag").onclick = () => document.querySelector("aside").classList.add("open");
$("closecart").onclick = () =>
  document.querySelector("aside").classList.remove("open");
$("reset").onclick = () => location.reload();
$("sound").onclick = () => {
  voice = !voice;
  $("sound").textContent = voice ? "Voice on" : "Voice off";
  if (!voice) window.speechSynthesis?.cancel();
};
const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
if (!Speech) $("mic").hidden = true;
else
  $("mic").onclick = () => {
    const rec = new Speech();
    rec.lang = "en-IN";
    rec.onresult = (e) => {
      $("prompt").value = e.results[0][0].transcript;
      $("prompt").focus();
    };
    rec.onerror = () =>
      bubble("Speech recognition unavailable. Try typing instead.");
    rec.onend = () => ($("mic").style.color = "");
    rec.start();
    $("mic").style.color = "#e76429";
  };
const invite = new URLSearchParams(location.hash.slice(1)).get("join");
if (invite) {
  $("group").textContent = "Copy my items to host cart";
  $("groupNote").hidden = false;
  $("groupNote").textContent =
    "Group invite · Choose dishes in the host’s city, then copy them to the host. Only the host confirms the group order.";
  $("review").hidden = true;
  $("review").style.display = "none";
}
$("group").onclick = async () => {
  try {
    if (invite) {
      await api("contribute", { code: invite });
      $("group").disabled = true;
      $("groupNote").textContent =
        "Items copied. The host can review and confirm.";
      $("confirm").hidden = true;
      return;
    }
    const { code } = await api("invite", {});
    $("link").value = location.origin + "/#join=" + code;
    $("link").hidden = false;
    $("link").select();
    $("groupNote").hidden = false;
    $("groupNote").textContent =
      "Share this single-use link privately. Valid for 15 minutes. A new link replaces it.";
    try {
      await navigator.clipboard.writeText($("link").value);
      $("group").textContent = "Copied · Generate another";
    } catch {}
  } catch (err) {
    $("groupNote").hidden = false;
    $("groupNote").textContent = err.message;
  }
};
async function refresh() {
  const cart = await api("tools/view_cart", {});
  const qty = cart.items.reduce((sum, x) => sum + x.quantity, 0);
  $("count").textContent = qty + " item" + (qty === 1 ? "" : "s");
  $("bag").textContent = "Cart " + qty;
  $("items").replaceChildren();
  if (!qty) {
    const empty = element("div", "", "empty");
    empty.innerHTML =
      '<svg width="66" height="66" viewBox="0 0 66 66"><circle cx="33" cy="33" r="33" fill="#fff2e3"/><g fill="none" stroke="#b05226" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"><path d="M18 29h30l-4 17H22zM24 29l6-9m12 9-6-9M29 35v5m8-5v5"/></g></svg>';
    empty.append(
      "Your cart is empty",
      document.createElement("br"),
      element("small", "Ask Genie to find your first dish."),
    );
    $("items").append(empty);
  }
  for (const line of cart.items) {
    const row = element("div", "", "line"),
      controls = element("div", "", "qty");
    row.append(element("b", line.name), element("span", "₹" + line.line_total));
    for (const sign of [-1, 1]) {
      const btn = element("button", sign === 1 ? "+" : "−");
      btn.onclick = async () => {
        if (busy) return;
        busy = true;
        try {
          const result = await api("tools/add_to_cart", {
            dish_id: line.dish_id,
            quantity: line.quantity + sign,
            mode: "set",
          });
          if (result.status !== "ok")
            bubble(result.status.replaceAll("_", " "));
          $("confirm").hidden = true;
          await refresh();
        } catch (e) {
          bubble(e.message);
        } finally {
          busy = false;
        }
      };
      if (sign === 1) controls.append(element("span", line.quantity));
      controls.append(btn);
    }
    row.append(controls);
    $("items").append(row);
  }
  $("total").textContent = "₹" + (cart.subtotal ?? 0);
  $("review").disabled = !qty;
  const { order } = await api("latest");
  if (order && order.id !== tracking) {
    controller?.abort();
    controller = new AbortController();
    tracking = order.id;
    watch(order, controller.signal).catch((e) => {
      if (e.name !== "AbortError")
        bubble("Tracking paused. Refresh to reconnect.");
    });
  }
}
async function watch(order, signal) {
  let last;
  await readLines(
    await api("events/" + order.id, undefined, "GET", signal),
    (update) => {
      const state = update.state.replaceAll("_", " ").toLowerCase();
      $("tracking").hidden = false;
      $("tracking").replaceChildren(
        element("strong", "Order · " + state),
        element(
          "div",
          "#" + order.id.slice(0, 8) + " · ₹" + order.cart.subtotal,
        ),
      );
      if (last && last !== state) bubble("Order update · " + state);
      last = state;
    },
  );
}
async function send(text) {
  if (!text.trim() || busy) return;
  if (invite && /^(yes|confirm|ha|place|checkout|preview)/i.test(text.trim())) {
    $("bag").click();
    return;
  }
  busy = true;
  $("closecart").click();
  $("confirm").hidden = true;
  $("prompt").value = "";
  bubble(text, "you");
  const trace = append(element("details", ""));
  const summary = element("summary", "Checking…");
  trace.append(summary);
  let n = 0,
    answer;
  try {
    await readLines(await api("chat", { text, conversation }), (event) => {
      if (event.tool) {
        summary.textContent = ++n + " tool call" + (n === 1 ? "" : "s");
        trace.append(
          element(
            "div",
            event.tool.replaceAll("_", " ") + " · " + event.status,
          ),
        );
      }
      if (event.error) throw Error(event.error);
      if (event.delta) {
        if (!n) trace.remove();
        answer ??= bubble("");
        answer.textContent += event.delta;
      }
      if (event.done) {
        $("confirm").hidden = !event.pending || !!invite;
        if (invite && event.pending) {
          answer.textContent =
            answer.textContent.split("Place this simulated")[0] +
            "Open Cart to copy these items to your host.";
        }
        say(answer.textContent);
      }
      scrollEnd();
    });
    await refresh();
  } catch (e) {
    bubble(e.message);
  } finally {
    busy = false;
    $("prompt").focus();
  }
}
$("composer").onsubmit = (e) => {
  e.preventDefault();
  send($("prompt").value);
};
document
  .querySelectorAll("[data-q]")
  .forEach((b) => (b.onclick = () => send(b.dataset.q)));
async function init() {
  if (!token)
    sessionStorage.token = token = (
      await api("eval/token", {
        city: "Bengaluru",
        diet: "veg",
        budget: 500,
        allergens: [],
      })
    ).token;
  profile = await api("me");
  if (invite) $("bag").click();
  const hour = Number(
    new Date().toLocaleString("en-GB", {
      hour: "2-digit",
      timeZone: "Asia/Kolkata",
    }),
  );
  const meal = hour < 11 ? "breakfast" : hour < 16 ? "lunch" : "dinner";
  const idea = document.querySelector(".ideas button:nth-child(2)");
  idea.dataset.q = "A quick vegetarian " + meal;
  idea.lastChild.textContent = " Quick veg " + meal;
  $("city").textContent = profile.city + " ⌄";
  $("account").textContent = sessionStorage.member ? "Sign out" : "Sign in";
  const diet = {
    veg: "Vegetarian",
    jain: "Jain",
    nonveg: "Non-veg",
    eggetarian: "Eggetarian",
  }[profile.diet];
  $("preferences").replaceChildren(
    element("div", diet + " · ₹" + profile.budget + " budget"),
    element(
      "div",
      profile.allergens.length
        ? "Avoid " + profile.allergens.join(", ")
        : "No allergens listed",
    ),
    element("small", profile.address || "City centre · " + profile.city),
  );
  await refresh();
}
setInterval(() => {
  if (!busy && !$("link").hidden && document.visibilityState === "visible")
    refresh().catch(() => {});
}, 5000);
init().catch((e) => bubble(e.message));
