"""
Quantum Study Agent - web app (Streamlit)
Nebius x NVIDIA Global AI Hackathon 2026 - Personal AI track

Run locally:   streamlit run streamlit_app.py

Three tabs:
- Explore: an exact, interactive picture of one-qubit states (Bloch sphere +
  density-matrix heat map). No AI involved - every number is computed.
- Study: the AI tutor loop (lesson -> questions -> grading -> review pages),
  backed by NVIDIA Nemotron on Nebius Token Factory. A learning path starts
  from the basics (state vectors) and unlocks each step after the one before.
- My progress: the learner profile (saved to the learner's account).

Signed-in learners stay signed in on their device and continue where they
stopped; without an account set up, the profile lives in the browser session
and can be downloaded as JSON.
"""

import hashlib
import importlib
import json
import os
import re
import threading
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import numpy as np
import streamlit as st

st.set_page_config(page_title="Quantum Study Agent", page_icon="⚛️", layout="wide")

# Secrets from Streamlit Cloud -> environment, before the LLM client is created.
try:
    for key in ("NEBIUS_API_KEY", "TAVILY_API_KEY", "SUPABASE_URL", "SUPABASE_KEY"):
        if key in st.secrets and not os.environ.get(key):
            os.environ[key] = st.secrets[key]
    ACCESS_CODE = st.secrets.get("ACCESS_CODE")
except Exception:            # no secrets file when running locally
    ACCESS_CODE = None

import curriculum  # noqa: E402  (after env setup)
import figures  # noqa: E402
import labs  # noqa: E402
import ui  # noqa: E402
import homework  # noqa: E402
import profile_store  # noqa: E402
import rewards  # noqa: E402
import store  # noqa: E402
import quantum_viz as qv  # noqa: E402
import tutor  # noqa: E402

# After an update the server can keep an OLD copy of our own modules in memory
# while this file is already new (seen live: "module 'tutor' has no attribute
# 'lesson_plan'"). So remember when each module's file was last changed, and
# load a module again from disk when its file is newer than what we loaded.
_loaded = st.__dict__.setdefault("_qsa_module_times", {})
for _module in (qv, curriculum, profile_store, store, tutor, homework, rewards,
                figures):
    try:
        _changed = os.path.getmtime(_module.__file__)
    except OSError:
        continue
    if _loaded.setdefault(_module.__name__, _changed) != _changed:
        importlib.reload(_module)
        _loaded[_module.__name__] = _changed

MAX_WRONG_PER_LEVEL = 2   # after this many misses at a level: back to the lesson
NEED = profile_store.CORRECT_IN_A_ROW_TO_PASS


ss = st.session_state


# ---------------------------------------------------------------- cookies
# "Stay signed in on this device": when the screen sleeps, the browser drops
# its connection and Streamlit starts a brand-new session with empty memory.
# Two small cookies let the new session skip the access code and sign in again.
#
# Python cannot see or set the browser's cookies here (on Streamlit Cloud the
# server is never sent them - checked live), so a tiny script in the page does
# both: it writes the cookies we ask for and reports the two it finds.
GATE_COOKIE, SESSION_COOKIE = "qsa_gate", "qsa_session"
REMEMBER_DAYS = 7
_BRIDGE_JS = """
export default function(component) {
    const { data, setStateValue } = component;
    for (const [name, value] of Object.entries(data.set || {})) {
        const age = value ? data.days * 86400 : 0;
        document.cookie = `${name}=${encodeURIComponent(value)}; path=/; ` +
                          `max-age=${age}; SameSite=Lax; Secure`;
    }
    const found = {};
    for (const part of document.cookie.split(';')) {
        const i = part.indexOf('=');
        const name = part.slice(0, i).trim();
        if (data.names.includes(name)) found[name] = decodeURIComponent(part.slice(i + 1));
    }
    const text = JSON.stringify(found);
    if (window.__qsaCookies !== text) {      // report only when something changed
        window.__qsaCookies = text;
        setStateValue('cookies', found);
    }
}
"""


def cookie_bridge() -> None:
    """Mount the script. ss.browser_cookies stays None until the browser has
    answered (a moment after the page opens), then holds what it found."""
    ss.setdefault("browser_cookies", None)
    try:
        bridge = st.components.v2.component("qsa_cookie_bridge", js=_BRIDGE_JS)
        found = bridge(key="cookie_bridge", on_cookies_change=lambda: None,
                       data={"set": ss.get("cookies", {}), "days": REMEMBER_DAYS,
                             "names": [GATE_COOKIE, SESSION_COOKIE]}).cookies
    except Exception:              # no bridge (old Streamlit): just no remembering
        found = {}
    if found is not None:
        ss.browser_cookies = dict(found)


def cookie(name: str) -> str | None:
    return (ss.get("browser_cookies") or {}).get(name)


def want_cookie(name: str, value: str) -> None:
    """Ask for a cookie to be set ("" = delete it). The bridge writes it the
    next time the page is drawn."""
    ss.setdefault("cookies", {})[name] = value


def stop() -> None:
    st.stop()


cookie_bridge()


# ---------------------------------------------------------------- access gate
def _secret(name: str) -> str | None:
    try:
        return st.secrets.get(name) or None
    except Exception:
        return None


# A second code only for the hackathon judges: it can be switched off on its
# own (delete JUDGE_ACCESS_CODE in the Secrets) without changing the main code.
JUDGE_ACCESS_CODE = _secret("JUDGE_ACCESS_CODE")


def gate_hash(code: str | None = None) -> str:
    """What the cookie stores instead of the code itself."""
    return hashlib.sha256(f"qsa-gate:{code or ACCESS_CODE}".encode()).hexdigest()


def valid_codes() -> list[str]:
    return [c for c in (ACCESS_CODE, JUDGE_ACCESS_CODE) if c]


def access_gate() -> None:
    """Protect the shared API credits on the public demo."""
    if not ACCESS_CODE or ss.get("unlocked"):
        return
    if cookie(GATE_COOKIE) in {gate_hash(c) for c in valid_codes()}:
        ss.unlocked = True                     # this device entered a code before
        return
    st.title("⚛️ Quantum Study Agent")
    code = st.text_input("Access code", type="password",
                         help="The code is in the hackathon submission's testing "
                              "instructions.")
    if code:
        if code in valid_codes():
            ss.unlocked = True
            want_cookie(GATE_COOKIE, gate_hash(code))
            st.rerun()
        st.error("Wrong code.")
    stop()


access_gate()

EMPTY_PROFILE = {"learner": {"goal": "", "interests": []}, "concepts": {}, "assignments": []}


# ---------------------------------------------------------------- accounts
def finish_login(client, user) -> None:
    """Load (or create) the learner's profile and open the app."""
    profile = store.load_profile(client, user.id)
    if profile is None:
        profile = json.loads(json.dumps(EMPTY_PROFILE))
        store.save_profile(client, user.id, profile)
    ss.db, ss.user_id, ss.user_email = client, user.id, user.email
    ss.profile, ss.saved = profile, store.fingerprint(profile)
    ss.stage = "start"
    load_resume()


# What a lesson or question in progress consists of. Saved inside the profile
# after every step, so a learner who was interrupted lands where they stopped.
RESUME_KEYS = ["concept", "material", "level", "stage", "objective", "cards",
               "lesson", "figure", "figure_numbers", "card", "simpler", "try_pick", "wrong_this_level",
               "asked", "question", "show_hint", "result", "passed",
               "last_answer", "review", "session_weak", "was_mastered"]
RESUME_STAGES = ("lesson", "question", "feedback")


def save_resume() -> None:
    profile = ss.get("profile")
    if profile is None:
        return
    if ss.get("stage") in RESUME_STAGES and ss.get("concept"):
        snap = {key: ss.get(key) for key in RESUME_KEYS}
        if ss.concept in curriculum.BY_ID:
            snap["material"] = None          # built-in primer: no need to store it
        profile["resume"] = snap
    else:
        profile.pop("resume", None)


def load_resume() -> None:
    snap = ss.profile.get("resume")
    if not snap or snap.get("stage") not in RESUME_STAGES:
        return
    try:
        for key in RESUME_KEYS:
            ss[key] = snap.get(key)
        if ss.material is None:
            ss.material = curriculum.material(ss.concept)
        # JSON turns the card numbers into text; turn them back.
        ss.simpler = {int(k): v for k, v in (snap.get("simpler") or {}).items()}
        if not 1 <= int(ss.level) <= profile_store.MAX_LEVEL:
            raise ValueError("level out of range")   # an old, broken snapshot
        ss.homework = None
        ss.resumed = True
    except Exception:                         # a damaged snapshot must never
        ss.profile.pop("resume", None)        # lock the learner out
        ss.stage = "start"


def read_email_link() -> None:
    """E-mail links open the app as ?token_hash=...&type=recovery|email.
    Check the token once, then remove it from the address bar."""
    params = st.query_params
    token, link_type = params.get("token_hash"), params.get("type")
    if not token or link_type not in ("recovery", "email", "signup"):
        return
    st.query_params.clear()          # a token works only once - never re-use it
    try:
        client = store.new_client()
        user = store.verify_link(client, token, link_type)
    except Exception as exc:
        ss.link_error = f"{exc} Please request a new link."
        return
    if link_type == "recovery":      # signed in, but must choose a new password first
        ss.reset_client, ss.reset_user = client, user
    else:                            # e-mail confirmed: sign straight in
        finish_login(client, user)


def new_password_form() -> None:
    st.title("⚛️ Quantum Study Agent")
    st.subheader("Choose a new password")
    with st.form("new_password"):
        first = st.text_input("New password", type="password",
                              help="At least 6 characters.")
        again = st.text_input("Repeat new password", type="password")
        if st.form_submit_button("Save new password", type="primary"):
            if len(first) < 6:
                st.error("The password needs at least 6 characters.")
            elif first != again:
                st.error("The two passwords are not the same.")
            else:
                try:
                    user = store.set_password(ss.reset_client, ss.reset_user.email, first)
                    finish_login(ss.reset_client, user)
                except Exception as exc:
                    st.error(str(exc))
                    stop()
                del ss.reset_client, ss.reset_user
                st.rerun()
    stop()


def account_gate() -> None:
    """Sign in so the learner profile follows the learner to any device."""
    if not store.configured() or ss.get("user_id"):
        return
    read_email_link()
    if ss.get("user_id"):
        return
    if ss.get("reset_user"):
        new_password_form()
    # Once per session, as soon as the browser has reported its cookies:
    # sign in again with the remembered session.
    if not ss.get("cookie_tried") and ss.get("browser_cookies") is not None:
        ss.cookie_tried = True
        token = cookie(SESSION_COOKIE)
        if token:
            try:
                client = store.new_client()
                finish_login(client, store.restore(client, token))
            except Exception:
                want_cookie(SESSION_COOKIE, "")      # no longer valid: forget it
            else:
                # A remembered token works once: store its successor right away.
                want_cookie(SESSION_COOKIE, store.refresh_token(client) or "")
            st.rerun()
    st.title("⚛️ Quantum Study Agent")
    st.write("Sign in to keep your progress - it is saved to your account, so you "
             "can continue on any device.")
    if ss.get("link_error"):
        st.error(ss.pop("link_error"))
    sign_in_tab, sign_up_tab, forgot_tab = st.tabs(
        ["Sign in", "Create account", "Forgot password?"])
    for tab, new in ((sign_in_tab, False), (sign_up_tab, True)):
        with tab, st.form(f"auth_{new}"):
            email = st.text_input("E-mail")
            password = st.text_input("Password", type="password",
                                     help="At least 6 characters." if new else None)
            if st.form_submit_button("Create account" if new else "Sign in",
                                     type="primary"):
                try:
                    client = store.new_client()
                    user = (store.sign_up if new else store.sign_in)(
                        client, email.strip(), password)
                    finish_login(client, user)
                except Exception as exc:
                    st.error(str(exc))
                    stop()
                st.rerun()
    with forgot_tab, st.form("forgot"):
        st.write("We will e-mail you a link to choose a new password.")
        email = st.text_input("E-mail", key="forgot_email")
        if st.form_submit_button("Send reset link", type="primary"):
            try:
                store.send_password_reset(store.new_client(), email.strip())
            except Exception as exc:
                st.error(str(exc))
                stop()
            # Same message whether or not the address has an account,
            # so the form cannot be used to find out who is signed up.
            st.success("If an account exists for this address, a reset link is "
                       "on its way.")
    stop()


def today() -> date:
    """The learner's own calendar day (the server runs on UTC)."""
    try:
        return datetime.now(ZoneInfo(st.context.timezone)).date()
    except Exception:
        return date.today()


def display_name(learner: dict) -> str:
    return (learner.get("nick") or learner.get("first") or learner.get("name")
            or "").strip()


def concept_title(concept: str) -> str:
    return curriculum.BY_ID[concept]["title"] if concept in curriculum.BY_ID else concept


def autosave() -> None:
    """Write the profile to the learner's account whenever it has changed."""
    if not ss.get("user_id"):
        return
    now = store.fingerprint(ss.profile)
    if now != ss.get("saved"):
        try:
            store.save_profile(ss.db, ss.user_id, ss.profile)
            ss.saved = now
        except Exception as exc:
            st.warning(f"Could not save your progress just now ({exc}). "
                       "It will be retried on your next click.")


account_gate()

if ss.get("user_id"):
    # Keep the session alive and remember its current token on this device.
    try:
        token, checked = store.refresh_token(ss.db), True
    except Exception:                 # network hiccup: keep going, check next time
        token, checked = None, False
    if checked and token is None:     # session ended (e.g. signed out elsewhere)
        for key in list(ss.keys()):
            if key not in ("unlocked", "cookies"):
                del ss[key]
        want_cookie(SESSION_COOKIE, "")
        ss.cookie_tried = True
        st.rerun()
    if checked:
        want_cookie(SESSION_COOKIE, token)

# Match the figures to the viewer's light/dark theme.
try:
    qv.set_theme(st.context.theme.type == "dark")
except Exception:
    qv.set_theme(False)
ss.setdefault("profile", json.loads(json.dumps(EMPTY_PROFILE)))
ss.setdefault("stage", "start")
save_resume()
autosave()   # catches changes from a run that ended early with st.rerun()


# ---------------------------------------------------------------- header
st.title("⚛️ Quantum Study Agent")
st.caption("A personal, stateful study agent for quantum computing · "
           "NVIDIA Nemotron on Nebius Token Factory")
if ss.get("user_id"):
    learner = ss.profile.setdefault("learner", {})
    left, right = st.columns([4, 1])
    points = ss.profile.get("points", 0)
    lvl, run = rewards.level(points), rewards.streak(ss.profile, today())
    hello = f"👋 Hi, **{display_name(learner)}** · " if display_name(learner) else ""
    fire = f" · 🔥 **{run}**-day streak" if run else ""
    left.markdown(f"{hello}{lvl['badge']} **{lvl['name']}** · ⭐ **{points}** "
                  f"points{fire}")
    if right.button("Sign out"):
        save_resume()
        autosave()
        store.sign_out(ss.db)
        for key in list(ss.keys()):
            if key not in ("unlocked", "cookies"):
                del ss[key]
        want_cookie(SESSION_COOKIE, "")
        ss.cookie_tried = True
        st.rerun()
    if not display_name(learner):
        with st.form("name_form", border=False):
            box, save = st.columns([3, 1], vertical_alignment="bottom")
            name = box.text_input("What should we call you?", max_chars=30,
                                  placeholder="Your first name or a nickname")
            if save.form_submit_button("Save") and name.strip():
                learner["nick"] = name.strip()
                st.rerun()
    if ss.pop("resumed", False):
        st.info(f"▶️ Welcome back - **{concept_title(ss.concept)}** is waiting where "
                "you stopped, in the 📘 **Study** tab.")

ui.css()
TABS = ["🔭 Explore", "📘 Study", "🗂️ My progress"]
try:      # open on Study when a lesson or question is waiting there
    tab_explore, tab_study, tab_profile = st.tabs(
        TABS, default=TABS[1] if ss.stage != "start" else None)
except TypeError:                                  # older Streamlit
    tab_explore, tab_study, tab_profile = st.tabs(TABS)


# ================================================================ EXPLORE
def state_picker(label: str, key: str, default: str):
    names = list(qv.NAMED_STATES) + ["custom"]
    choice = st.selectbox(label, names, index=names.index(default), key=f"{key}_sel")
    if choice == "custom":
        theta = st.slider("θ (tilt from |0⟩, degrees)", 0, 180, 60, key=f"{key}_th")
        phi = st.slider("φ (relative phase, degrees)", 0, 359, 0, key=f"{key}_ph")
    else:
        theta, phi = qv.NAMED_STATES[choice]
    name = choice if choice != "custom" else f"θ={theta}°, φ={phi}°"
    return qv.density_from_state(qv.pure_state(theta, phi)), name


def show_numbers(rho: np.ndarray) -> None:
    r = qv.bloch_vector(rho)
    phase = "—" if abs(rho[0, 1]) < 1e-9 else f"{np.degrees(-np.angle(rho[0, 1])) % 360:.1f}°"
    ui.stats([("P(0) = ρ₀₀", f"{rho[0, 0].real:.3f}"),
              ("P(1) = ρ₁₁", f"{rho[1, 1].real:.3f}"),
              ("coherence |ρ₀₁|", f"{abs(rho[0, 1]):.3f}"),
              ("relative phase φ", phase),
              ("purity Tr(ρ²)", f"{qv.purity(rho):.3f}",
               f"arrow length |r| = {np.linalg.norm(r):.3f}")])


LABS = ["One pure state", "Mix two states", "Gate circuit", "Measurement lab",
        "Two qubits: correlations", "Making entanglement"]

with tab_explore:
    st.caption("Play with the ideas from the lessons. Everything here is computed "
               "exactly by the app - no AI, no waiting.")
    mode = st.radio("What do you want to try?", LABS, horizontal=True)

    if mode == "One pure state":
        left, right = st.columns([1, 2])
        with left:
            rho, name = state_picker("State", "pure", "|+⟩")
            st.info("A **pure** state always sits **on the surface** of the sphere "
                    "(length 1, purity 1). Change φ and watch only the off-diagonal "
                    "entries rotate - the probabilities on the diagonal stay put.")
        with right:
            st.plotly_chart(qv.bloch_figure([{"rho": rho, "label": name,
                                             "color": qv.COLOR_A}]),
                            width="stretch")
        show_numbers(rho)
        st.plotly_chart(qv.matrix_figure(rho, f"ρ = |ψ⟩⟨ψ| for {name}"),
                        width="stretch")
        ui.explain(labs.pure_insight(rho, name), labs.TRIES["pure"])

    elif mode == "Gate circuit":
        labs.circuit_lab()
    elif mode == "Measurement lab":
        labs.measure_lab()
    elif mode == "Two qubits: correlations":
        labs.pair_lab()
    elif mode == "Making entanglement":
        labs.pair_parts_lab()
    else:
        left, right = st.columns([1, 2])
        with left:
            rho_a, name_a = state_picker("State A", "a", "|0⟩")
            rho_b, name_b = state_picker("State B", "b", "|+⟩")
            p = st.slider("p = probability of A", 0.0, 1.0, 0.6, 0.05)
            rho = qv.mix(p, rho_a, rho_b)
            st.info(f"ρ = {p:.2f}·ρ(A) + {1 - p:.2f}·ρ(B). The mixture is the "
                    "**straight line between A and B** - so it lands **inside** "
                    "the sphere: shorter vector, smaller coherence, purity < 1.")
        with right:
            st.plotly_chart(qv.bloch_figure([
                {"rho": rho_a, "label": f"A {name_a}", "color": qv.COLOR_A},
                {"rho": rho_b, "label": f"B {name_b}", "color": qv.COLOR_B},
                {"rho": rho, "label": "mixture", "color": qv.COLOR_MIX},
            ], chord=True), width="stretch")
        show_numbers(rho)
        ui.explain(labs.mix_insight(p, rho_a, rho_b, rho), labs.TRIES["mix"])
        with st.expander("The three density matrices"):
            st.plotly_chart(qv.matrix_figure(rho, f"Mixture (p = {p:.2f})"),
                            width="stretch")
            c1, c2 = st.columns(2)
            c1.plotly_chart(qv.matrix_figure(rho_a, f"A: {name_a}", show_scale=False),
                            width="stretch")
            c2.plotly_chart(qv.matrix_figure(rho_b, f"B: {name_b}", show_scale=False),
                            width="stretch")


# ================================================================ STUDY
def concept_record():
    return profile_store.get_concept(ss.profile, ss.concept)


OWN = "✍️ My own material"
MAX_OWN_CHARS = 6000   # every model call sends the whole text: keep it to 1-2 pages


def own_material_problem(concept: str, material: str) -> str | None:
    """What is wrong with a learner's own topic, or None. A name that is
    empty would save progress under a blank card; a name that matches a
    learning-path step would mix the pasted text into that step's progress,
    pictures and homework."""
    if not concept:
        return "Please give your topic a name."
    taken = {s["id"].lower() for s in curriculum.PATH} | \
            {s["title"].lower() for s in curriculum.PATH}
    if concept.lower() in taken:
        return (f"'{concept}' is already a step of the learning path. "
                "Please pick another name for your own topic.")
    if len(material) > MAX_OWN_CHARS:
        return (f"Please keep your material under {MAX_OWN_CHARS:,} characters "
                f"(it has {len(material):,}).")
    return None
ICONS = {"locked": "🔒", "new": "⬜", "learning": "📘",
         "review_due": "🔁", "mastered": "✅"}
LABELS = {"locked": "locked", "new": "not started", "learning": "in progress",
          "review_due": "review due", "mastered": "mastered"}


def path_overview(recommended: str | None = None) -> None:
    """The learning path as cards that wrap to the window width: basics
    first, each step unlocks the next. The recommended step is framed."""
    items = []
    for i, step in enumerate(curriculum.PATH):
        state = curriculum.status(ss.profile, step["id"])
        rec = ss.profile["concepts"].get(step["id"])
        level = rec["level"] if rec else 0
        items.append({"top": f"step {i + 1}", "title": step["title"],
                      "bar": (level, 3),
                      "sub": f"{ICONS[state]} {LABELS[state]} · level {level}/3",
                      "highlight": step["id"] == recommended,
                      "dim": state == "locked"})
    ui.cards(items, min_px=165)


def show_assignment(a: dict) -> None:
    """One homework card: what to do, the book section, the checked links."""
    with st.container(border=True):
        st.markdown(f"**{concept_title(a['concept'])}** · given {a['created']}"
                    + (f" · gap: *{a['weak_point']}*" if a.get("weak_point") else ""))
        st.write(a["task"])
        if a.get("book"):
            b = a["book"]
            st.markdown(f"📖 **{b['section']}**, pp. {b['pages']}  \n{b['book']}")
        for link in a.get("links", []):
            st.markdown(f"🔗 [{link['title']}]({link['url']}) "
                        f"· ✓ link checked {link['checked_on']}")
        if not a.get("links") and a.get("web_search", "ok") != "ok":
            st.caption(f"Web resources: {a['web_search']}.")
        st.caption("When you have done it, the agent will ask you two short "
                   "check questions about it.")


# Credit protection: every learner account may start this many model calls a
# day (lessons, questions, grading, homework; background writing included).
# Change it with DAILY_CALL_LIMIT in the Secrets.
try:
    DAILY_CALL_LIMIT = int(_secret("DAILY_CALL_LIMIT") or 200)
except ValueError:
    DAILY_CALL_LIMIT = 200


def use_call() -> bool:
    """Count one model call for today; False once today's limit is reached."""
    profile = ss.get("profile")
    if profile is None:
        return True
    usage = profile.setdefault("usage", {})
    if usage.get("date") != str(today()):
        usage.update(date=str(today()), calls=0)
    if usage["calls"] >= DAILY_CALL_LIMIT:
        return False
    usage["calls"] += 1
    return True


LIMIT_TEXT = ("You have reached today's limit of AI steps for this account (it "
              "protects the project's shared model credits). Everything in the "
              "🔭 Explore tab still works - and the AI tutor is back tomorrow.")


def friendly_error(exc: Exception) -> str:
    """Say what went wrong in words a learner can act on."""
    text = f"{type(exc).__name__} {exc}".lower()
    status = getattr(exc, "status_code", None)
    if status == 402 or any(w in text for w in ("insufficient", "balance", "credit",
                                                 "quota", "billing", "payment")):
        return ("The AI tutor is paused: the project's model credits have run out. "
                "The 🔭 Explore tab still works, and the demo video in the README "
                "shows the tutor in action.")
    if status == 429 or "rate limit" in text or "too many requests" in text:
        return "The AI model is busy right now. Please try again in a minute."
    if status in (401, 403):
        return "The AI model refused the request (access key problem)."
    if "timeout" in text or "timed out" in text or "connection" in text:
        return "The AI model did not answer in time. Please try again."
    return f"The model call failed: {exc}"


def call(fn, *args, label: str = "Nemotron is thinking…"):
    """Run an LLM step with a spinner; show a friendly error instead of a trace."""
    if not use_call():
        st.warning(LIMIT_TEXT)
        st.stop()
    try:
        with st.spinner(label):
            return fn(*args)
    except Exception as exc:
        st.error(friendly_error(exc))
        with st.expander("Technical details"):
            # The provider's own words, so a problem can be diagnosed from a
            # screenshot (no keys are part of these messages).
            st.code(f"{type(exc).__name__}: {str(exc)[:400]}", wrap_lines=True)
        st.stop()


GAPS_SHOWN = 3


def profile_card(rec: dict, title: str, right: int, total: int) -> dict:
    """One step of the learner profile as a card: one fact per line and the
    gaps as a short list (newest first), so nothing runs together."""
    status = {"mastered": "mastered", "review": "needs review",
              "learning": "learning"}.get(rec.get("status"), "")
    rows = [("Correct answers", f"{right} / {total}" if total else "not started")]
    due = rec.get("next_review")
    if due:
        try:
            d = date.fromisoformat(due)
            late = d <= today()
            rows.append(("Next review", d.strftime("%d %b") + (" · due now" if late else ""),
                         late))
        except ValueError:
            rows.append(("Next review", due))
    weak = list(dict.fromkeys(h["weak_point"].strip() for h in reversed(rec["history"])
                              if h.get("weak_point")))
    card = {"top": f"Level {rec['level']}/3" + (f" · {status}" if status and total else ""),
            "title": title, "bar": (rec["level"], 3), "rows": rows}
    if weak:
        card.update(list_title="Gaps to work on",
                    list=[w[:1].upper() + w[1:] for w in weak[:GAPS_SHOWN]])
        if len(weak) > GAPS_SHOWN:
            card["more"] = f"+{len(weak) - GAPS_SHOWN} older"
    return card


def session_level(c: dict) -> int:
    """The level a new session opens at: one above the last level passed,
    never above the top level. A mastered step that got a wrong answer in a
    later review is back to "review" but still has level 3, so it reopens
    at level 3 instead of a level 4 that does not exist."""
    return max(1, min(profile_store.MAX_LEVEL, c.get("level", 0) + 1))


def begin_session(concept: str, material: str, keep_gaps: bool = False) -> None:
    """Start a session on one concept. It runs until the learner stops it."""
    ss.concept, ss.material = concept, material
    ss.homework = None
    if not keep_gaps:
        ss.session_weak = None
    c = concept_record()
    if concept in curriculum.BY_ID:
        c["prerequisites"] = curriculum.BY_ID[concept]["prerequisites"]
    ss.was_mastered = c["level"] >= profile_store.MAX_LEVEL
    ss.level = session_level(c)
    ss.asked = []
    start_level()


def lesson_key(concept: str, level: int, material: str) -> str:
    return f"{concept}:{level}:v4:{hashlib.sha256(material.encode()).hexdigest()[:8]}"


def prefetch_lesson(concept: str, level: int, fresh: bool = False) -> None:
    """Write a lesson the learner will probably open next (the recommended
    step, or the next level) in a background thread, so the click itself has
    nothing left to wait for. One at a time; never for a lesson already saved."""
    if concept not in curriculum.BY_ID or not 1 <= level <= profile_store.MAX_LEVEL:
        return
    material = curriculum.material(concept)
    key = lesson_key(concept, level, material)
    if fresh:                  # a newly written lesson for "Back to the lesson"
        key = "fresh:" + key
    collect_lesson()           # keep a finished one before starting the next
    running = ss.get("lesson_prefetch")
    if not fresh and key in ss.profile.get("lessons", {}):
        return
    if fresh and (ss.get("fresh_plan") or {}).get("key") == key:
        return                                  # already written, waiting
    if running and running["thread"].is_alive():
        return                                  # one background lesson at a time
    if running and running["key"] == key and running["box"].get("plan"):
        return                                  # written, waiting to be collected
    if not use_call():
        return
    box: dict = {}
    options = figures.options(concept)

    def work() -> None:
        # Two tries: the provider sometimes refuses a call made at the same
        # moment as another one (the first question is written in parallel).
        for attempt in range(2):
            try:
                box["plan"] = tutor.lesson_plan(material, concept, level, options)
                if box["plan"]:
                    box.pop("error", None)
                    return
                box["error"] = "the reply did not have the lesson shape"
            except Exception as exc:           # the click falls back to a normal call
                box["error"] = f"{type(exc).__name__}: {exc}"[:200]
            time.sleep(3)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    ss.lesson_prefetch = {"thread": thread, "box": box, "key": key}


def collect_lesson(key: str | None = None) -> None:
    """Move a finished background lesson into the profile. With a key, wait
    for that lesson if it is the one being written."""
    running = ss.get("lesson_prefetch")
    if not running:
        return
    if running["thread"].is_alive():
        if running["key"] != key:
            return
        with st.spinner("Finishing your lesson…"):
            running["thread"].join()
    if running["box"].get("plan") and running["key"].startswith("fresh:"):
        ss.fresh_plan = {"key": running["key"], "plan": running["box"]["plan"]}
    elif running["box"].get("plan"):
        ss.profile.setdefault("lessons", {})[running["key"]] = running["box"]["plan"]
    elif running["key"] == key:
        # Say why the lesson is written again now, instead of failing silently.
        st.toast("Background lesson was not ready: "
                 + str(running["box"].get("error") or "unknown reason"))
    ss.lesson_prefetch = None


def start_level(fresh: bool = False) -> None:
    """Open the lesson for the current level.

    Speed: the objective and the four cards come from ONE model call, a lesson
    that was written before is kept in the profile and opens at once, and the
    likely next lesson is written in the background before it is asked for.
    fresh=True (after two misses) asks for a newly written lesson instead.
    """
    material = ss.material
    saved = ss.profile.setdefault("lessons", {})
    key = lesson_key(ss.concept, ss.level, material)
    plan = None
    if not fresh:
        collect_lesson(key)
        plan = saved.get(key)
    else:      # written in the background after the first miss, if it is ready
        collect_lesson("fresh:" + key)
        ready = ss.pop("fresh_plan", None)
        if ready and ready["key"] == "fresh:" + key:
            plan = saved[key] = ready["plan"]
    if plan is None:
        plan = call(tutor.lesson_plan, material, ss.concept, ss.level,
                    figures.options(ss.concept),
                    label="Writing your lesson - this can take up to a minute…")
        if plan and ss.concept in curriculum.BY_ID:
            saved[key] = plan
    if plan:
        ss.objective, ss.cards, ss.lesson = plan["objective"], plan["cards"], None
    else:
        # The cards did not have the right shape: teach the old way, with one
        # plain lesson text. The learner always gets a lesson.
        ss.objective = call(tutor.learning_objective, material, ss.concept, ss.level)
        ss.cards = None
        ss.lesson = call(tutor.micro_lesson, material, ss.concept, ss.level,
                         ss.objective)
    # The picture is the model's pick from our catalogue, checked by code.
    ss.figure = figures.valid(ss.concept, (plan or {}).get("figure"))
    ss.figure_numbers = figures.clean_numbers(ss.figure,
                                              (plan or {}).get("figure_numbers"))
    ss.card, ss.simpler, ss.try_pick = 0, {}, None
    ss.wrong_this_level = 0
    ss.stage = "lesson"
    prefetch_question()        # written in the background while the lesson is read
    # The lesson after this one is written now as well, so "Next level" has
    # nothing left to wait for: the next level, or after the last level the
    # next step on the path.
    if ss.level < profile_store.MAX_LEVEL:
        prefetch_lesson(ss.concept, ss.level + 1)
    else:
        ids = [s["id"] for s in curriculum.PATH]
        if ss.concept in ids[:-1]:
            prefetch_lesson(ids[ids.index(ss.concept) + 1], 1)


def weak_points() -> list[str]:
    c = concept_record()
    weak = [h["weak_point"] for h in c["history"] if h["weak_point"]]
    return weak + [g for a in ss.profile.get("assignments", [])
                   if a["concept"] == ss.concept
                   for chk in a.get("checks", []) for g in chk["gaps"] if g]


def question_slot() -> tuple:
    """Which question a prefetched one is meant for."""
    return (ss.concept, ss.level, len(ss.asked))


def prefetch_question() -> None:
    """Start writing the next question in a background thread, so it is ready
    (or nearly ready) when the learner asks for it. The thread only talks to
    the model - it never touches the page."""
    if not use_call():
        return                      # today's limit: the normal call will say so
    args = (ss.material, ss.concept, ss.level, weak_points(), list(ss.asked),
            ss.objective)
    box: dict = {}

    def work() -> None:
        try:
            box["question"] = tutor.generate_question(*args)
        except Exception as exc:               # fall back to a normal call later
            box["error"] = exc

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    ss.prefetch = {"thread": thread, "box": box, "slot": question_slot()}


def add_points(n: int, why: str) -> None:
    """Points: +1 lesson finished, +1 warm-up right, +1/+2/+3 for a correct
    answer at level 1/2/3. Saved in the learner profile."""
    st.toast(f"⭐ +{n} · {why}")
    for message in rewards.add_points(ss.profile, n, today()):
        st.toast(message)       # streak, streak bonus, new level


CARD_NAMES = ["You already know", "The new idea", "Worked example", "Your turn"]


def explain_again(text: str) -> None:
    """'I didn't get it' - show a real picture and say the card more simply."""
    i = ss.card
    if ss.simpler.get(i):
        with st.container(border=True):
            if ss.get("figure") and i != 1:      # card 2 already shows it
                figures.show(ss.concept, ss.figure, f"again{i}",
                             ss.get("figure_numbers"))
            st.write(ss.simpler[i])
    elif st.button("🤔 I didn't get it - show me", key=f"simpler_{i}"):
        # Usually already written with the lesson, so this opens at once.
        ready = (ss.cards or {}).get("simpler", {}).get(("bridge", "idea", "example")[i])
        if ready:
            ss.simpler[i] = ready
        else:
            with st.spinner("Finding a simpler way…"):
                ss.simpler[i] = call(tutor.explain_differently,
                                     concept_title(ss.concept), ss.objective, text)
        st.rerun()


def lesson_cards_view() -> None:
    """The lesson as four small cards, one at a time."""
    cards, i = ss.cards, ss.card
    st.progress((i + 1) / 4, text=f"Card {i + 1} of 4 · {CARD_NAMES[i]}")
    if i == 0:
        st.markdown(f"#### 🧩 {CARD_NAMES[0]}")
        st.write(cards["bridge"])
        explain_again(cards["bridge"])
    elif i == 1:
        st.markdown(f"#### 💡 {CARD_NAMES[1]}")
        has_figure = bool(ss.get("figure"))
        left, right = st.columns([1, 1]) if has_figure else (st.container(), None)
        with left:
            st.code(cards["idea"], language=None, wrap_lines=True)
            explain_again(cards["idea"])
        if has_figure:
            with right:
                figures.show(ss.concept, ss.figure, "idea", ss.get("figure_numbers"))
    elif i == 2:
        st.markdown(f"#### ✏️ {CARD_NAMES[2]}")
        for n, step in enumerate(cards["example"], 1):
            st.code(f"{n}. {step['step']}", language=None, wrap_lines=True)
            st.markdown(f":orange-badge[💡 Why?] {step['why']}")
        explain_again("\n".join(f"{x['step']} ({x['why']})" for x in cards["example"]))
    else:
        t = cards["try_it"]
        st.markdown(f"#### 🎯 {CARD_NAMES[3]}")
        st.caption("A warm-up. It does not count for your level - just try.")
        if ss.try_pick is None:
            pick = st.radio(t["question"], t["options"], index=None, key=f"try_{ss.level}")
            if st.button("Check", type="primary", disabled=pick is None):
                ss.try_pick = t["options"].index(pick)
                if ss.try_pick == t["correct"]:
                    add_points(1, "warm-up right")
                st.rerun()
        else:
            st.markdown(f"**{t['question']}**")
            for n, option in enumerate(t["options"]):
                mark = ("✅" if n == t["correct"] else
                        "❌" if n == ss.try_pick else "▫️")
                st.write(f"{mark} {option}")
            if ss.try_pick == t["correct"]:
                st.success(f"Right! {t['explanation']}")
            else:
                st.warning(f"Not this time - and that is fine here. {t['explanation']}")

    back, forward = st.columns(2)
    if i > 0 and back.button("← Back", width="stretch"):
        ss.card -= 1
        st.rerun()
    if i < 3:
        if forward.button("Continue →", type="primary", width="stretch"):
            ss.card += 1
            st.rerun()
    elif ss.try_pick is not None:
        if forward.button("Start the questions →", type="primary", width="stretch"):
            add_points(1, "lesson finished")
            next_question()
            st.rerun()


PART = re.compile(r"\(([a-e])\)\s+")
SYMBOLS = ["ψ", "φ", "θ", "ρ", "⟨", "⟩", "|", "√", "²", "π", "†", "·"]
KEYBOARD_NOTE = ("No need for special symbols: a plain keyboard is fine - psi, phi, "
                 "sqrt(2), |0>, <phi|psi>, ^2. Or add one with ➕.")


def split_parts(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Split "... (a) ... (b) ... (c) ..." into the intro and its parts, so each
    part gets its own answer box. Anything else comes back as one piece."""
    marks = list(PART.finditer(text))
    letters = [m.group(1) for m in marks]
    if len(marks) < 2 or letters != list("abcde")[:len(marks)]:
        return text.strip(), []
    ends = [m.start() for m in marks[1:]] + [len(text)]
    parts = [(m.group(1), text[m.end():end].strip()) for m, end in zip(marks, ends)]
    return text[:marks[0].start()].strip(), parts


def add_symbol(key: str, symbol: str) -> None:
    ss[key] = (ss.get(key) or "") + symbol


def answer_box(label: str, key: str, height: int = 110) -> str:
    """An answer box with a small symbol picker. A picked symbol is added at
    the END of the text (the page cannot know where the cursor is)."""
    text = st.text_area(label, key=key, height=height)
    with st.popover("➕ symbol"):
        st.caption("Adds the symbol at the end of your answer.")
        cols = st.columns(6)
        for i, symbol in enumerate(SYMBOLS):
            cols[i % 6].button(symbol, key=f"{key}_sym{i}", on_click=add_symbol,
                               args=(key, symbol))
    return text


def next_question() -> None:
    question, pre = None, ss.pop("prefetch", None)
    if pre and pre["slot"] == question_slot():
        with st.spinner("Writing your question…"):
            pre["thread"].join(timeout=180)
        question = pre["box"].get("question")
    if question is None:
        question = call(tutor.generate_question, ss.material, ss.concept, ss.level,
                        weak_points(), ss.asked, ss.objective,
                        label="Writing your question…")
    ss.question = question
    ss.asked.append(ss.question["question"])
    ss.show_hint = False
    ss.stage = "question"


def needs_homework_gate(action: str) -> bool:
    """Open homework first? Ask once before new material (a new session, the
    next level, another round) and every time before even more homework, so
    assignments do not pile up. Saying "continue" holds for the rest of the day."""
    todo = homework.open_assignments(ss.profile)
    if not todo:
        return False
    if action != "homework" and ss.get("hw_ok") == today():
        return False
    return True


def ask_homework_gate(action: str, **data) -> None:
    ss.gate = {"action": action, **data}
    st.rerun()


def run_action(action: str, data: dict) -> None:
    """Do what the learner asked for before the homework question came up."""
    if action == "start":
        begin_session(data["concept"], data["material"])
    elif action == "level":
        ss.level = min(profile_store.MAX_LEVEL, ss.level + 1)
        start_level()
    elif action == "keep":
        begin_session(data["concept"], data["material"], keep_gaps=True)
    elif action == "homework":
        make_homework()


def homework_key() -> tuple:
    return (ss.concept, ss.session_weak, len(ss.asked))


def prefetch_homework() -> None:
    """Start writing the homework while the learner reads the 'Session
    finished' page: search, link checks and the model take ~20-25 s, and most
    of that is over by the time "Done for today" is pressed. The thread only
    builds the assignment; it is stored in the profile only if the learner
    asks for it. One per finished session."""
    if (ss.get("hw_prefetch") or {}).get("key") == homework_key():
        return
    if not use_call():
        return                      # today's limit: the normal call will say so
    args = (ss.concept, concept_title(ss.concept), ss.material, ss.session_weak)
    box: dict = {}

    def work() -> None:
        try:
            box["record"] = homework.build(*args)
        except Exception as exc:               # fall back to a normal call later
            box["error"] = exc

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    ss.hw_prefetch = {"thread": thread, "box": box, "key": homework_key()}


def make_homework() -> None:
    ready = ss.pop("hw_prefetch", None)
    try:
        with st.spinner("Preparing your homework (checking every link)…"):
            record = None
            if ready and ready["key"] == homework_key():
                ready["thread"].join()             # usually finished already
                record = ready["box"].get("record")
            if record is None:
                if not use_call():
                    ss.homework, ss.homework_error = {}, LIMIT_TEXT
                    return
                record = homework.build(ss.concept, concept_title(ss.concept),
                                        ss.material, ss.session_weak)
            ss.homework = homework.add(ss.profile, record)
    except Exception as exc:
        ss.homework = {}
        ss.homework_error = friendly_error(exc)


def homework_gate() -> None:
    """The question itself, shown instead of the Study page while it is open."""
    gate, todo = ss.gate, homework.open_assignments(ss.profile)
    with st.container(border=True):
        st.subheader(f"📚 You have {len(todo)} open homework")
        for a in todo:
            st.markdown(f"- **#{a['id']} · {concept_title(a['concept'])}** · given "
                        f"{a['created']}")
        if gate["action"] == "homework":
            st.write("A new homework now would make it "
                     f"{len(todo) + 1}. Finishing the open ones first keeps them "
                     "from piling up.")
            first, second = "Finish without new homework", "Give me one more anyway"
        else:
            st.write("Do you want to check your homework before you go on? Open "
                     "homework that waits too long piles up.")
            first, second = "Check my homework first", "Continue without it"
        c1, c2 = st.columns(2)
        if c1.button(first, type="primary", width="stretch", key="gate_first"):
            ss.gate = None
            if gate["action"] == "homework":
                ss.homework, ss.homework_skipped = {}, True
            else:
                ss.stage = "start"          # the homework cards are at the top there
            st.rerun()
        if c2.button(second, width="stretch", key="gate_second"):
            ss.gate = None
            if gate["action"] != "homework":
                ss.hw_ok = today()
            run_action(gate["action"], gate)
            st.rerun()


def welcome_back() -> None:
    """Session start: what is waiting for the learner before new material -
    homework to check and spaced-repetition reviews that are due."""
    due = [s["id"] for s in curriculum.PATH
           if curriculum.status(ss.profile, s["id"]) == "review_due"]
    todo = homework.open_assignments(ss.profile)
    if not due and not todo:
        return
    st.subheader("👋 Welcome back")
    for concept in due:
        st.info(f"🔁 **Review due:** {concept_title(concept)} - it is recommended "
                "below, so a quick round keeps it fresh.")
    for a in todo:
        with st.container(border=True):
            st.markdown(f"📚 **Homework #{a['id']}** · {concept_title(a['concept'])} "
                        f"· given {a['created']}")
            st.caption(a["task"])
            if a.get("checks"):
                st.caption(f"Checked {len(a['checks'])}x so far - not passed yet.")
            if a["check_questions"]:
                if st.button("I did it - check me", key=f"check_{a['id']}"):
                    ss.checking, ss.check_results, ss.check_extra = a["id"], None, None
                    ss.stage = "check"
                    st.rerun()
            elif st.button("Mark as done", key=f"done_{a['id']}"):
                a["status"], a["done_on"] = "done", str(date.today())
                st.rerun()
    st.divider()


def check_homework() -> None:
    """Two short questions that someone who did the homework can answer.

    2/2 right -> done. One wrong -> one extra question on that gap.
    Extra wrong, or both wrong -> a short review page on what is missing.
    """
    a = next(x for x in ss.profile["assignments"] if x["id"] == ss.checking)
    st.subheader(f"Homework check · #{a['id']} {concept_title(a['concept'])}")
    check = ss.get("check_results")
    if check is None:
        st.write("Answer in a line or two - no need to be formal.")
        answers = [answer_box(q["question"], f"hw_{a['id']}_{i}", height=100)
                   for i, q in enumerate(a["check_questions"])]
        st.caption(KEYBOARD_NOTE)
        if st.button("Check my answers", type="primary",
                     disabled=not all(x.strip() for x in answers)):
            with st.spinner("Checking your answers…"):
                ss.check_results = call(homework.check, a, answers)
            ss.check_extra = None
            st.rerun()
        if st.button("Back"):
            ss.stage = "start"
            st.rerun()
        return

    def show(r: dict) -> None:
        st.markdown(f"**{r['question']}**  \nYour answer: {r['answer']}")
        if r["correct"]:
            st.success(f"✅ {r['feedback']}")
        else:
            st.error(f"Not yet - {r['feedback']}")
            with st.expander("Expected answer"):
                st.write(r["expected_answer"])

    def review_pages(pages: list[str]) -> None:
        st.markdown("#### 📖 What is missing")
        st.write("Read this, then have another look at the homework resources. "
                 "The gap will also come up in your next questions.")
        for page in pages:
            st.code(page, language=None, wrap_lines=True)

    for r in check["results"]:
        show(r)
    extra, extra_done = check["extra"], ss.get("check_extra")

    if a["status"] == "done" and not extra:
        st.balloons()
        st.success("Homework done! 🎉")
    elif check["reviews"]:                       # both wrong: teach, no extra question
        st.warning("Both answers need work, so here is a short review instead of "
                   "another question. The homework stays open - retry it later.")
        review_pages(check["reviews"])
    elif extra and extra_done is None:           # one wrong: one more question
        st.info("One miss. One more question on that idea - get it right and the "
                "homework counts as done.")
        answer = answer_box(extra["question"], f"hw_{a['id']}_extra", height=100)
        if st.button("Check this answer", type="primary", disabled=not answer.strip()):
            with st.spinner("Checking…"):
                ss.check_extra = call(homework.check_extra, a, extra, answer.strip())
            st.rerun()
        return
    elif extra:
        st.divider()
        show(extra_done["result"])
        if a["status"] == "done":
            st.balloons()
            st.success("That was just a slip - homework done! 🎉")
        else:
            st.warning("This idea is not solid yet. The homework stays open - "
                       "retry it later.")
            review_pages([extra_done["review"]])
    if st.button("Back to start", type="primary"):
        ss.stage, ss.check_results, ss.check_extra = "start", None, None
        st.rerun()


with tab_study:
    if ss.get("gate"):
        homework_gate()
    elif ss.stage == "start":
        welcome_back()
        st.subheader("Start a session")
        st.write("One idea at a time: a short lesson, then questions that climb "
                 "**recall → apply → transfer**. Pass a level with "
                 f"**{NEED} correct answers in a row**. Study as long as you like - "
                 "press *Finish for today* whenever you want to stop.")
        st.markdown("#### Your learning path")
        rec_id, reason = curriculum.recommend(ss.profile)
        path_overview(rec_id)
        st.info(f"**Recommended now:** {curriculum.BY_ID[rec_id]['title']} - {reason}.")
        # Start writing that lesson now, while the learner reads this page.
        collect_lesson()
        _rec = ss.profile.get("concepts", {}).get(rec_id, {})
        prefetch_lesson(rec_id, session_level(_rec))

        skip = st.toggle("Let me pick any step (skip ahead)",
                         help="Locked steps open when the step before them is "
                              "mastered. Turn this on if you already know the basics.")
        options = [s["id"] for s in curriculum.PATH
                   if skip or curriculum.is_unlocked(ss.profile, s["id"])] + [OWN]
        choice = st.selectbox(
            "What do you want to study?", options, index=options.index(rec_id),
            format_func=lambda c: c if c == OWN else curriculum.BY_ID[c]["title"])
        if choice == OWN:
            concept = st.text_input("Concept name", "my_topic", max_chars=60).strip()
            material = st.text_area("Paste a paragraph from a paper or lecture notes",
                                    height=180, max_chars=MAX_OWN_CHARS,
                                    help=f"200 to {MAX_OWN_CHARS:,} characters "
                                         "(about one or two pages).").strip()
        else:
            concept, material = choice, curriculum.material(choice)

        if st.button("Start session", type="primary"):
            problem = own_material_problem(concept, material) if choice == OWN else None
            if problem is None and len(material) < 200:
                problem = "Please paste at least 200 characters of material."
            if problem:
                st.warning(problem + " (No API call was made.)")
                st.stop()
            if needs_homework_gate("start"):
                ask_homework_gate("start", concept=concept, material=material)
            begin_session(concept, material)
            st.rerun()

    elif ss.stage == "check":
        check_homework()

    else:
        c = concept_record()
        st.progress(min(c["level"] * NEED + c["streak"], 3 * NEED) / (3 * NEED),
                    text=f"Question {len(ss.asked)} · Level {ss.level}/3 "
                         f"({tutor.DIFFICULTY_NAMES.get(ss.level, '')}) · "
                         f"streak {c['streak']}/{NEED}")

        if ss.stage == "lesson":
            st.subheader(f"Lesson · {tutor.DIFFICULTY_NAMES[ss.level]}")
            st.success(f"**Goal:** {ss.objective}")
            if ss.cards:
                lesson_cards_view()
                if st.button("Leave this lesson", key="leave_lesson"):
                    ss.stage = "start"
                    st.rerun()
            else:
                st.code(ss.lesson, language=None, wrap_lines=True)
                st.caption("Tip: open the 🔭 Explore tab to see any matrix from this "
                           "lesson on the Bloch sphere.")
                if st.button("I'm ready - ask me", type="primary"):
                    next_question()
                    st.rerun()

        elif ss.stage == "question":
            st.subheader("Question")
            intro, parts = split_parts(ss.question["question"])
            st.markdown(intro)
            if st.button("💡 Hint"):
                ss.show_hint = True
            if ss.show_hint:
                st.info(ss.question.get("hint") or "Look back at the lesson example.")
            n = len(ss.asked)
            if parts:                   # one box per part: (a), (b), (c) ...
                given = []
                for letter, text in parts:
                    st.markdown(f"**({letter})** {text}")
                    given.append(answer_box(f"Your answer to ({letter})",
                                            f"ans_{n}_{letter}", height=90))
                answer = "\n".join(f"({letter}) {text.strip() or '(no answer)'}"
                                   for (letter, _), text in zip(parts, given))
                ready = any(text.strip() for text in given)
            else:
                answer = answer_box("Your answer", f"ans_{n}", height=140)
                ready = bool(answer.strip())
            st.caption(KEYBOARD_NOTE)
            if st.button("Submit answer", type="primary", disabled=not ready):
                result = call(tutor.grade_answer, ss.question, answer)
                passed = profile_store.record_attempt(c, ss.level, result["correct"],
                                                      result.get("weak_point"))
                ss.result, ss.passed, ss.last_answer = result, passed, answer
                ss.review = None
                if result["correct"]:
                    add_points(ss.level, f"correct at level {ss.level}")
                if not result["correct"]:
                    ss.wrong_this_level += 1
                    ss.session_weak = result.get("weak_point") or ss.session_weak
                    ss.review = call(tutor.review_page, ss.material, ss.concept,
                                     result.get("weak_point") or "", ss.question, answer)
                ss.stage = "feedback"
                st.rerun()
            if st.button("Finish for today", key="stop_in_question"):
                ss.asked.pop()                       # this one was not answered
                ss.stage = "done"
                ss.end_reason = (f"{len(ss.asked)} questions today. "
                                 f"Next review: {c['next_review'] or 'not set yet'}.")
                st.rerun()

        elif ss.stage == "feedback":
            st.subheader("Question")
            st.markdown(ss.question["question"])
            st.markdown("**Your answer:**  \n" + ss.last_answer.replace("\n", "  \n"))
            if ss.result["correct"]:
                st.success(f"✅ Correct - {ss.result['feedback']}")
            else:
                st.error(f"Not yet - {ss.result['feedback']}")
                with st.expander("Model answer"):
                    st.code(ss.question["expected_answer"], language=None, wrap_lines=True)
                st.subheader("Review page")
                st.code(ss.review, language=None, wrap_lines=True)

            if ss.passed:
                st.balloons()
                st.success(f"Level {ss.level} passed ({NEED} correct in a row)!")

            if not ss.result["correct"] and ss.wrong_this_level >= MAX_WRONG_PER_LEVEL:
                st.info(f"{MAX_WRONG_PER_LEVEL} misses at this level - let's look at "
                        "the lesson once more, then try fresh questions.")
                label, action = "Back to the lesson →", "relearn"
            elif ss.passed and ss.level >= profile_store.MAX_LEVEL:
                label, action = "Finish - concept mastered!", "mastered"
            elif ss.passed:
                label, action = "Next level →", "level"
            else:
                label, action = "Next question →", "question"
                if (ss.get("prefetch") or {}).get("slot") != question_slot():
                    prefetch_question()      # ready by the time feedback is read
            if action == "level":
                prefetch_lesson(ss.concept, ss.level + 1)   # next level's lesson
            if (action == "question" and not ss.result["correct"]
                    and ss.wrong_this_level == MAX_WRONG_PER_LEVEL - 1):
                # One more miss sends the learner back to a new lesson: start
                # writing it now, so "Back to the lesson" has nothing to wait for.
                prefetch_lesson(ss.concept, ss.level, fresh=True)

            go, stop = st.columns([2, 1])
            if action != "mastered" and stop.button("Finish for today", width="stretch"):
                ss.stage = "done"
                ss.end_reason = (f"{len(ss.asked)} questions today. "
                                 f"Next review: {c['next_review'] or 'not set yet'}.")
                st.rerun()
            if go.button(label, type="primary", width="stretch"):
                if action == "relearn":
                    start_level(fresh=True)
                elif action == "mastered":
                    ss.stage = "done"
                    title = curriculum.BY_ID.get(ss.concept, {}).get("title", ss.concept)
                    ss.end_reason = f"'{title}' mastered! Next review: {c['next_review']}."
                    opened = ([] if ss.was_mastered else
                              curriculum.newly_unlocked(ss.profile, ss.concept))
                    if opened:
                        ss.end_reason += " 🔓 Unlocked: " + ", ".join(
                            curriculum.BY_ID[o]["title"] for o in opened) + "."
                elif action == "level":
                    if needs_homework_gate("level"):
                        ask_homework_gate("level")
                    ss.level = min(profile_store.MAX_LEVEL, ss.level + 1)
                    start_level()
                else:
                    next_question()
                st.rerun()

        elif ss.stage == "done":
            st.subheader("Session finished")
            st.info(ss.end_reason)
            if ss.get("homework") is None:
                # The learner chooses: another short round now, or stop and get
                # homework. Homework is stored only once they stop, so continuing
                # does not pile up assignments; it is written in the background
                # from here, so the button has little left to wait for.
                prefetch_homework()
                just_mastered = (not ss.was_mastered and
                                 concept_record()["level"] >= profile_store.MAX_LEVEL)
                if just_mastered and ss.concept in curriculum.BY_ID:
                    nxt, _ = curriculum.recommend(ss.profile)
                else:
                    nxt = ss.concept
                st.caption("Stop here and get homework, or carry on.")
                col1, col2 = st.columns(2)
                if col1.button(f"Keep going with {concept_title(nxt)}", width="stretch"):
                    material = (curriculum.material(nxt) if nxt in curriculum.BY_ID
                                else ss.material)
                    if needs_homework_gate("keep"):
                        ask_homework_gate("keep", concept=nxt, material=material)
                    begin_session(nxt, material, keep_gaps=True)
                    st.rerun()
                if col2.button("Done for today - give me homework", type="primary",
                               width="stretch"):
                    if needs_homework_gate("homework"):
                        ask_homework_gate("homework")
                    make_homework()
                    st.rerun()
            if ss.get("homework_error"):
                st.warning("Could not prepare homework this time. "
                           + ss.pop("homework_error"))
            if ss.get("homework_skipped") and ss.homework == {}:
                st.info("No new homework this time - your open homework is waiting at "
                        "the top of the Study tab.")
            if ss.homework:
                st.subheader("📚 Your homework")
                show_assignment(ss.homework)
            if ss.get("homework") is not None:
                st.write("Your homework is saved. Next time, the Study tab starts "
                         "with **I did it - check me**." if ss.get("user_id") else
                         "Your progress is in the 🗂️ **My progress** tab - download "
                         "it to keep it.")
                if st.button("Start a new session"):
                    ss.stage, ss.homework_skipped = "start", False
                    st.rerun()


# ================================================================ PROFILE
with tab_profile:
    me = ss.profile.setdefault("learner", {})
    points = ss.profile.get("points", 0)
    lvl, run = rewards.level(points), rewards.streak(ss.profile, today())
    st.subheader(f"{lvl['badge']} {display_name(me) or 'Your profile'}")
    ui.stats([("level", f"{lvl['badge']} {lvl['name']}"),
              ("⭐ points", points, "lesson +1 · warm-up +1 · answer +1/+2/+3"),
              ("🔥 days in a row", run, "bonus every 7 days: +10, +20, +30 …")],
             min_px=170)
    if lvl["next_at"]:
        st.progress(lvl["progress"], text=f"{lvl['next_at'] - points} points to "
                                          f"the next level: {lvl['next_name']}")
    else:
        st.progress(1.0, text="Top level reached.")
    st.markdown("**Badges**")
    ui.cards([{"title": f"{b['badge']} {b['name']}" if b["earned"] else f"🔒 {b['name']}",
               "sub": "earned" if b["earned"] else b["how"], "dim": not b["earned"],
               "links": ui.share_links(
                   f"I just earned the {b['badge']} {b['name']} badge on Quantum Study "
                   "Agent, a study agent for quantum computing built on NVIDIA "
                   f"Nemotron. {store.APP_URL}") if b["earned"] else None}
              for b in rewards.badges(ss.profile)], min_px=170)

    if ss.get("user_id"):
        with st.expander("✏️ Edit my name"):
            with st.form("profile_form", border=False):
                f1, f2, f3 = st.columns(3)
                first = f1.text_input("First name", me.get("first", ""), max_chars=30)
                last = f2.text_input("Last name", me.get("last", ""), max_chars=30)
                nick = f3.text_input("Nickname", me.get("nick") or me.get("name", ""),
                                     max_chars=30)
                st.caption("The app greets you by your nickname. Leave the nickname "
                           "empty to be greeted by your first name.")
                if st.form_submit_button("Save", type="primary"):
                    me.update(first=first.strip(), last=last.strip(), nick=nick.strip())
                    me.pop("name", None)
                    ss.name_saved = True
                    st.rerun()
            if ss.pop("name_saved", False):
                st.success(f"Saved. The app now calls you **{display_name(me) or '-'}**.")
            st.caption(f"Account e-mail: {ss.user_email}")

    st.subheader("Your learner profile")
    where = ("It is saved to your account after every step, so you can continue "
             "on any device." if ss.get("user_id") else
             "It lives only in this browser session; download it to keep it, "
             "upload it next time to continue.")
    st.write("This is everything the agent remembers about you. The model itself "
             "forgets everything between calls - this profile **is** its memory. "
             + where)
    concepts = ss.profile["concepts"]
    order = [s["id"] for s in curriculum.PATH]
    if concepts:
        items = []
        for name, rec in sorted(concepts.items(),
                                key=lambda kv: order.index(kv[0]) if kv[0] in order
                                else len(order)):
            total = len(rec["history"])
            right = sum(h["correct"] for h in rec["history"])
            title = curriculum.BY_ID[name]["title"] if name in curriculum.BY_ID else name
            items.append(profile_card(rec, title, right, total))
        ui.cards(items, min_px=260)
    else:
        st.caption("No sessions yet.")

    tasks = ss.profile.get("assignments", [])
    if tasks:
        st.subheader("Homework")
        for a in reversed(tasks):
            with st.expander(f"#{a['id']} · {concept_title(a['concept'])} · "
                             f"{a['created']} · {a['status']}"):
                show_assignment(a)

    st.download_button("Download my profile (JSON)",
                       json.dumps(ss.profile, indent=2, ensure_ascii=False),
                       file_name="learner_profile.json", mime="application/json")
    uploaded = st.file_uploader("Continue from a saved profile", type="json")
    if uploaded is not None and st.button("Load this profile"):
        ss.profile = json.load(uploaded)
        st.success("Profile loaded.")


save_resume()
autosave()
