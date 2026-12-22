#!/usr/bin/env node
/**
 * Deterministic Playwright headless browser inspector (0 LLM tokens).
 * Captures:
 *   1. console.error & uncaught pageerror
 *   2. HTTP 4xx/5xx responses & failed network requests
 *   3. DOM health (blank screen, horizontal overflow, buttons, error banners, visible copy)
 *   4. PNG screenshots per route
 *
 * Usage:
 *   node browser_inspect.mjs --url http://127.0.0.1:5173 --routes / --out report.json --screenshot-dir ./shots [--project-root /path] [--timeout-ms 25000]
 */
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const AI_TEAM_HOME = path.resolve(__dirname, "..");

function parseArgs(argv) {
  const args = {
    url: "",
    routes: ["/"],
    out: "",
    screenshotDir: "",
    projectRoot: process.cwd(),
    timeoutMs: 25000,
    waitMs: 1200,
    viewportWidth: 1440,
    viewportHeight: 900,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    const next = () => (i + 1 < argv.length ? argv[++i] : "");
    if (a === "--url") args.url = next();
    else if (a === "--routes") {
      const raw = next();
      args.routes = raw
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      if (!args.routes.length) args.routes = ["/"];
    } else if (a === "--out") args.out = next();
    else if (a === "--screenshot-dir") args.screenshotDir = next();
    else if (a === "--project-root") args.projectRoot = next();
    else if (a === "--timeout-ms") args.timeoutMs = Math.max(5000, parseInt(next(), 10) || 25000);
    else if (a === "--wait-ms") args.waitMs = Math.max(200, parseInt(next(), 10) || 1200);
  }
  return args;
}

async function loadPlaywright(projectRoot) {
  const candidates = [
    path.join(AI_TEAM_HOME, "package.json"),
    path.join(projectRoot, "package.json"),
    path.join(projectRoot, "frontend", "package.json"),
    path.join(process.cwd(), "package.json"),
  ];
  for (const pkgPath of candidates) {
    try {
      const base = fs.existsSync(pkgPath) ? pkgPath : path.join(path.dirname(pkgPath), "noop.js");
      const req = createRequire(base);
      for (const modName of ["playwright", "playwright-core"]) {
        try {
          const resolved = req.resolve(modName);
          const mod = await import(pathToFileURL(resolved).href);
          return mod.default || mod;
        } catch {
          // try next
        }
      }
    } catch {
      // try next
    }
  }
  try {
    const mod = await import("playwright");
    return mod.default || mod;
  } catch {
    return null;
  }
}

function writeReport(outPath, data) {
  const json = JSON.stringify(data, null, 2);
  if (outPath) {
    fs.mkdirSync(path.dirname(path.resolve(outPath)), { recursive: true });
    fs.writeFileSync(outPath, json + "\n", "utf-8");
  }
  process.stdout.write(json + "\n");
}

function safeSlug(route) {
  const s = route.replace(/^\/+/, "").replace(/[^a-zA-Z0-9_-]+/g, "_") || "home";
  return s.slice(0, 40);
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.url) {
    writeReport(args.out, {
      status: "config_error",
      error: "Missing --url argument",
    });
    process.exit(2);
  }

  const pw = await loadPlaywright(args.projectRoot);
  if (!pw || !pw.chromium) {
    writeReport(args.out, {
      status: "missing_playwright",
      error: "Playwright is not installed in AI_team or target project.",
      install_hint: `cd ${AI_TEAM_HOME} && npm install -D playwright && npx playwright install chromium`,
    });
    process.exit(0);
  }

  let browser = null;
  const routeResults = [];
  const baseUrl = args.url.replace(/\/+$/, "");

  try {
    browser = await pw.chromium.launch({ headless: true });
    const context = await browser.newContext({
      viewport: { width: args.viewportWidth, height: args.viewportHeight },
    });

    if (args.screenshotDir) {
      fs.mkdirSync(path.resolve(args.screenshotDir), { recursive: true });
    }

    for (let idx = 0; idx < args.routes.length; idx++) {
      const route = args.routes[idx];
      const fullUrl = route.startsWith("http://") || route.startsWith("https://")
        ? route
        : `${baseUrl}${route.startsWith("/") ? route : "/" + route}`;

      const page = await context.newPage();
      const consoleErrors = [];
      const pageErrors = [];
      const failedRequests = [];

      page.on("console", (msg) => {
        if (msg.type() === "error") {
          const text = msg.text();
          if (text && !text.includes("favicon.ico")) {
            consoleErrors.push(text.slice(0, 400));
          }
        }
      });
      page.on("pageerror", (err) => {
        pageErrors.push(String(err && err.message ? err.message : err).slice(0, 500));
      });
      page.on("response", (resp) => {
        const st = resp.status();
        const u = resp.url();
        if (st >= 400 && !u.endsWith("/favicon.ico")) {
          failedRequests.push({
            status: st,
            method: resp.request().method(),
            url: u.slice(0, 240),
          });
        }
      });
      page.on("requestfailed", (req) => {
        const u = req.url();
        if (!u.endsWith("/favicon.ico")) {
          failedRequests.push({
            status: 0,
            method: req.method(),
            url: u.slice(0, 240),
            failure: req.failure()?.errorText || "requestfailed",
          });
        }
      });

      let navError = "";
      let httpStatus = 0;
      const t0 = Date.now();
      try {
        const resp = await page.goto(fullUrl, {
          waitUntil: "domcontentloaded",
          timeout: args.timeoutMs,
        });
        httpStatus = resp ? resp.status() : 0;
        try {
          await page.waitForLoadState("networkidle", { timeout: Math.min(6000, args.timeoutMs) });
        } catch {
          // SSE / polling pages may never hit networkidle; continue cleanly
        }
        await page.waitForTimeout(args.waitMs);
      } catch (err) {
        navError = String(err && err.message ? err.message : err).slice(0, 400);
      }

      let dom = {
        title: "",
        text_len: 0,
        is_blank: true,
        horizontal_overflow_px: 0,
        buttons_total: 0,
        buttons_disabled: 0,
        unlabeled_buttons: 0,
        error_banners: [],
        visible_text_sample: "",
      };
      try {
        dom = await page.evaluate(() => {
          const bodyText = (document.body?.innerText || "").trim();
          const overflow = Math.max(0, Math.round((document.documentElement?.scrollWidth || 0) - window.innerWidth));
          const isVisible = (el) => {
            const st = window.getComputedStyle(el);
            if (!st || st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity) === 0) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          };
          const btns = Array.from(document.querySelectorAll("button, [role='button']")).filter(isVisible);
          const disabledCount = btns.filter((b) => b.disabled || b.getAttribute("aria-disabled") === "true").length;
          const unlabeled = btns.filter((b) => !(b.innerText || "").trim() && !b.getAttribute("aria-label") && !b.getAttribute("title")).length;
          const bannerEls = Array.from(document.querySelectorAll("[role='alert'], .error, .el-message--error, .ant-message-error, .alert-danger")).filter(isVisible);
          const banners = bannerEls
            .map((el) => (el.innerText || "").trim().slice(0, 180))
            .filter(Boolean)
            .slice(0, 5);
          return {
            title: document.title || "",
            text_len: bodyText.length,
            is_blank: bodyText.length < 15,
            horizontal_overflow_px: overflow,
            buttons_total: btns.length,
            buttons_disabled: disabledCount,
            unlabeled_buttons: unlabeled,
            error_banners: banners,
            visible_text_sample: bodyText.replace(/\s+/g, " ").slice(0, 500),
          };
        });
      } catch (err) {
        navError = navError || `dom_eval_error: ${String(err).slice(0, 200)}`;
      }

      let screenshotPath = "";
      if (args.screenshotDir) {
        const fname = `inspect-${idx + 1}-${safeSlug(route)}.png`;
        const fullShot = path.join(path.resolve(args.screenshotDir), fname);
        try {
          await page.screenshot({ path: fullShot, fullPage: false });
          screenshotPath = fullShot;
        } catch {
          screenshotPath = "";
        }
      }

      const serverErrors = failedRequests.filter((r) => r.status >= 500 || r.status === 0);
      const clientErrors = failedRequests.filter((r) => r.status >= 400 && r.status < 500);

      routeResults.push({
        route,
        url: fullUrl,
        http_status: httpStatus,
        duration_ms: Date.now() - t0,
        nav_error: navError,
        console_errors: consoleErrors.slice(0, 12),
        page_errors: pageErrors.slice(0, 10),
        server_errors: serverErrors.slice(0, 12),
        client_errors: clientErrors.slice(0, 12),
        dom,
        screenshot: screenshotPath,
      });
      await page.close();
    }

    const totalConsoleErrors = routeResults.reduce((s, r) => s + r.console_errors.length, 0);
    const totalPageErrors = routeResults.reduce((s, r) => s + r.page_errors.length, 0);
    const total5xx = routeResults.reduce((s, r) => s + r.server_errors.length, 0);
    const total4xx = routeResults.reduce((s, r) => s + r.client_errors.length, 0);
    const anyBlank = routeResults.some((r) => r.dom.is_blank);
    const anyNavErr = routeResults.some((r) => Boolean(r.nav_error));
    const maxOverflow = routeResults.reduce((m, r) => Math.max(m, r.dom.horizontal_overflow_px || 0), 0);

    const hasBlockingError = anyNavErr || anyBlank || totalPageErrors > 0 || totalConsoleErrors > 0 || total5xx > 0;

    writeReport(args.out, {
      status: hasBlockingError ? "fail" : (total4xx > 0 || maxOverflow > 8 ? "warn" : "ok"),
      url: baseUrl,
      routes_checked: routeResults.length,
      summary: {
        has_blocking_error: hasBlockingError,
        any_blank: anyBlank,
        any_nav_error: anyNavErr,
        console_errors: totalConsoleErrors,
        page_errors: totalPageErrors,
        server_5xx_or_net_errors: total5xx,
        client_4xx_errors: total4xx,
        max_horizontal_overflow_px: maxOverflow,
      },
      routes: routeResults,
    });
  } catch (err) {
    writeReport(args.out, {
      status: "runner_error",
      error: String(err && err.message ? err.message : err).slice(0, 600),
    });
    process.exit(1);
  } finally {
    if (browser) {
      try {
        await browser.close();
      } catch {
        // ignore
      }
    }
  }
}

main();
