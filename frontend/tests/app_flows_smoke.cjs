const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { chromium } = require('playwright');
const { expect } = require('playwright/test');

const base = process.env.QA_BASE_URL || 'http://127.0.0.1:8012';
const executablePath = [chromium.executablePath(), 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'].find(fs.existsSync);
const source = name => ({ name, mimeType: 'application/octet-stream', buffer: Buffer.from('fixture') });
const draft = { project_name: 'Reserva', initial_url: 'https://example.test', cases: [
  { id: 'CP-01', title: 'Confirmar reserva', steps: [{ name: 'Guardar', action_type: 'manual', instruction: 'Revisar control' }] },
], selectors: { guardar: 'TODO_SELECTOR: Guardar' }, test_data: {}, manual_checks: ['Confirmar selector'] };

async function run() {
  const browser = await chromium.launch({ headless: true, executablePath });
  try {
    for (const viewport of [{ width: 1280, height: 900 }, { width: 390, height: 844 }]) {
      const context = await browser.newContext({ viewport, acceptDownloads: true });
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      let starts = 0;
      let asks = [];
      let failExplain = false;
      let explainDelay = 180;
      let postman = 0;
      let karate = 0;
      let profile = null;
      await page.route('**/api/**', async route => {
        const endpoint = new URL(route.request().url()).pathname;
        if (endpoint === '/api/qa-profile') {
          if (route.request().method() === 'POST') {
            profile = route.request().postDataJSON();
            assert.deepEqual(Object.keys(profile).sort(), ['first_name', 'last_name']);
          }
          return route.fulfill({ json: { profile } });
        }
        if (!profile) return route.fulfill({ status: 428, json: { detail: 'Falta el nombre.' } });
        if (endpoint === '/api/explain') {
          await new Promise(resolve => setTimeout(resolve, explainDelay));
          return route.fulfill(failExplain
            ? { status: 502, body: '<html>Proxy error</html>', contentType: 'text/html' }
            : { body: 'Explicacion confirmada', contentType: 'text/plain' });
        }
        if (endpoint === '/api/chat/start') return route.fulfill({ json: { session_id: 'session-' + ++starts } });
        if (endpoint === '/api/chat/ask') {
          asks.push(JSON.parse(route.request().postData()));
          await new Promise(resolve => setTimeout(resolve, 80));
          return route.fulfill({ json: { answer: 'Respuesta del documento' } });
        }
        if (endpoint === '/api/testcases') return route.fulfill({ body: Buffer.from('xlsx-fixture'), contentType: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
        if (endpoint === '/api/playwright/generate') return route.fulfill({ json: { draft } });
        if (endpoint === '/api/playwright/download') return route.fulfill({ body: Buffer.from('zip-fixture'), contentType: 'application/zip' });
        if (endpoint === '/api/postman/analyze') {
          postman++;
          return route.fulfill({ json: { draft: { id: 'postman-' + postman, model: { readiness: {
            missing_data: [{ key: 'reservaId', reason: 'Dato de prueba', queryable: true }],
          } } } } });
        }
        if (endpoint === '/api/karate/generate') {
          karate++;
          return route.fulfill({ json: { draft: { id: 'karate-' + karate, project_name: 'Reserva', model: { readiness: {
            missing_data: [{ key: 'reservaId', reason: 'Dato de prueba', queryable: true }],
          } } } } });
        }
        if (endpoint.startsWith('/api/sql-assistant/data-queries/')) return route.fulfill({ json: { queries: [
          { key: 'reservaId', status: 'ready', sql: 'SELECT r.ID FROM QA.RESERVA r', bindings: [], note: '' },
        ] } });
        if (endpoint.includes('/download')) return route.fulfill({ body: Buffer.from('zip-fixture'), contentType: 'application/zip' });
        if (endpoint === '/api/sql-assistant/status') return route.fulfill({ json: { loaded: true } });
        if (endpoint === '/api/sql-assistant/conversation') return route.fulfill({ json: { thread: { messages: [] } } });
        if (endpoint === '/api/sql-assistant/conversation/messages') return route.fulfill({ json: { thread: { messages: [
          { role: 'assistant', status: 'ready', content: 'Consulta lista', sql: 'SELECT r.ID FROM QA.RESERVA r', assumptions: [] },
        ] } } });
        if (endpoint === '/api/sql-assistant/knowledge') return route.fulfill({ json: { items: [] } });
        if (endpoint === '/api/evidence/sessions') return route.fulfill({ json: { sessions: [] } });
        if (endpoint === '/api/quality-records') return route.fulfill({ json: { records: [] } });
        return route.fulfill({ status: 404, json: { detail: 'Ruta simulada no implementada: ' + endpoint } });
      });

      await page.goto(base + '/app/index.html');
      const declaration = page.getByRole('dialog');
      const badge = page.locator('.qa-identity');
      await expect(declaration).toBeVisible();
      await expect(declaration.locator('input')).toHaveCount(2);
      await page.keyboard.press('Escape');
      await expect(declaration).toBeVisible();
      await page.screenshot({ path: path.join(os.tmpdir(), 'qa-profile-' + viewport.width + '.png') });
      async function declare(first, last) {
        await declaration.getByLabel('Nombre').fill(first);
        await declaration.getByLabel('Apellido').fill(last);
        await declaration.getByText('Continuar').click();
        await expect(badge.locator('strong')).toHaveText(first + ' ' + last);
      }
      await declare('Ana', 'García');
      await page.reload();
      await expect(badge).toContainText('Ana García');
      await badge.click();
      await declaration.getByText('Cancelar').click();
      await expect(badge).toContainText('Ana García');
      await badge.click();
      await declare('Juan José', 'Pérez');
      await page.screenshot({ path: path.join(os.tmpdir(), 'qa-heading-' + viewport.width + '.png') });
      await expect(page.locator('body')).toHaveJSProperty('scrollWidth', viewport.width);
      await expect(page.locator('#viewTitle')).toHaveText('Inicio');
      for (const id of ['registro-ia', 'entendimiento', 'casos', 'playwright', 'postman', 'karate', 'evidencias', 'sql-query']) {
        if (viewport.width < 700) await page.locator('#mobileMenu').click();
        await page.locator('[data-view="' + id + '"]').click();
        if (id !== 'registro-ia') await expect(page.locator('#appView iframe')).toHaveCount(1);
        else {
          await page.locator('#btnNewQualityRow').click();
          await expect(page.locator('#qualityQa')).toHaveValue('Juan José Pérez');
          await page.locator('#modalClose').click();
        }
      }

      await page.goto(base + '/app/entendimiento.html');
      await expect(badge).toContainText('Juan José Pérez');
      await page.locator('#file').setInputFiles(source('A.docx'));
      await page.getByRole('button', { name: 'Procesar', exact: true }).click();
      await expect(page.locator('#out')).toHaveText('Procesando...');
      assert.equal(starts, 0, 'No se crea un chat al mostrar Procesando');
      await expect(page.locator('#chatbox')).toBeVisible();
      assert.equal(starts, 0, 'No se sube otra copia hasta que hay una pregunta');
      await page.locator('#chatQ').fill('Primera pregunta');
      await page.locator('#chatSend').dblclick();
      await expect(page.locator('.msg.assistant')).toHaveText('Respuesta del documento');
      assert.equal(asks.length, 1, 'No hay consultas duplicadas');
      await page.locator('#file').setInputFiles(source('B.docx'));
      await expect(page.locator('#chatbox')).toBeHidden();
      await page.getByRole('button', { name: 'Procesar', exact: true }).click();
      await expect(page.locator('#chatbox')).toBeVisible();
      await page.locator('#chatQ').fill('Pregunta del segundo documento');
      await page.locator('#chatSend').click();
      await expect(page.locator('.msg.assistant')).toHaveText('Respuesta del documento');
      assert.equal(starts, 2);
      assert.equal(asks[1].session_id, 'session-2', 'El segundo documento no usa la sesion anterior');
      failExplain = true;
      await page.getByRole('button', { name: 'Procesar', exact: true }).click();
      await expect(page.locator('#out')).toContainText('Error:');
      await expect(page.locator('#out')).not.toContainText('<html>');
      await expect(page.locator('#chatbox')).toBeHidden();

      failExplain = false;
      explainDelay = 1500;
      await page.getByRole('button', { name: 'Procesar', exact: true }).click();
      await page.locator('#request-cancel-control button').click();
      await expect(page.locator('#out')).toContainText('cancel');
      await expect(page.getByRole('button', { name: 'Procesar', exact: true })).toBeEnabled();

      await page.goto(base + '/app/casos.html');
      await page.locator('#file').setInputFiles(source('casos.docx'));
      const excel = page.waitForEvent('download');
      await page.getByRole('button', { name: 'Generar Excel', exact: true }).click();
      assert.match((await excel).suggestedFilename(), /\.xlsx$/);

      await page.goto(base + '/app/playwright_xlsx.html');
      await page.locator('#projectName').fill('Reserva');
      await page.locator('#filesInput').setInputFiles(source('casos.txt'));
      await page.locator('#generateButton').click();
      await expect(page.locator('#caseCount')).toHaveText('1');
      const playwright = page.waitForEvent('download');
      await page.locator('#downloadButton').click();
      await playwright;
      await page.locator('#newButton').click();
      await expect(page.locator('#result')).toBeHidden();

      for (const config of [
        { page: 'postman', files: '#sourceFiles', name: '#projectName', generate: '#analyzeBtn', reset: '#newPostmanCollection', result: '#resultPanel' },
        { page: 'karate', files: '#kSources', name: '#kProject', generate: '#kGenerate', reset: '#kNew', result: '#kResult' },
      ]) {
        await page.goto(base + '/app/' + config.page + '.html');
        for (let run = 0; run < 2; run++) {
          await page.locator(config.files).setInputFiles(source('collection.json'));
          await page.locator(config.name).fill('Reserva ' + run);
          const download = page.waitForEvent('download');
          await page.locator(config.generate).click();
          await download;
          await expect(page.locator(config.result)).toBeVisible();
          await expect(page.locator('.qa-data-query pre')).toContainText('SELECT r.ID');
          if (run === 0) {
            const picker = page.waitForEvent('filechooser');
            await page.locator(config.reset).click();
            await (await picker).setFiles([]);
            await expect(page.locator(config.result)).toBeHidden();
          }
        }
      }
      assert.equal(postman, 2);
      assert.equal(karate, 2);

      await page.goto(base + '/app/sql-query.html');
      await expect(page.locator('#sendMessage')).toBeEnabled();
      await page.locator('#userMessage').fill('Reservas de prueba');
      await page.locator('#sendMessage').click();
      await expect(page.locator('#messages pre')).toContainText('SELECT r.ID');
      await page.getByRole('tab', { name: 'Conocimiento funcional' }).click();
      await expect(page.locator('#knowledgeView')).toBeVisible();

      assert.deepEqual(errors, [], 'Sin errores JavaScript en las pantallas probadas');
      await page.screenshot({ path: path.join(os.tmpdir(), 'qa-audit-' + viewport.width + '.png'), fullPage: true });
      console.log(viewport.width + 'px: navegacion, sesiones, errores, Excel, ZIP, reinicios y SQL OK');
      await context.close();
    }
  } finally {
    await browser.close();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
