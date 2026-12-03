/**
 * TEST CANALES MASIVO - BACKEND (Node.js)
 * Prueba todos los canales con curl, detecta si necesitan proxy o transcodificador,
 * y genera un channels.js limpio con solo los que funcionan.
 * Uso: node test-channels-backend.js
 */
const { execSync } = require('child_process');
const fs = require('fs');
const path = require('path');
const channelsJsContent = fs.readFileSync(path.join(__dirname, 'channels.js'), 'utf8');
const arrayMatch = channelsJsContent.match(/export const channels\s*=\s*\[([\s\S]*?)\];/);
if (!arrayMatch) {
  console.error('ERROR: No se pudo extraer el array de canales de channels.js');
  process.exit(1);
}
const canales = [];
const objetoRegex = /\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}/g;
let match;
while ((match = objetoRegex.exec(arrayMatch[1])) !== null) {
  const objStr = match[0];
  try {
    const idMatch = objStr.match(/id:\s*(\d+)/);
    const nameMatch = objStr.match(/name:\s*"([^"]*)"/);
    const streamMatch = objStr.match(/stream:\s*"([^"]*)"/);
    const useProxyMatch = objStr.match(/useProxy:\s*(true|false)/);
    const statusMatch = objStr.match(/status:\s*"([^"]*)"/);
    if (idMatch && nameMatch && streamMatch) {
      canales.push({ id: parseInt(idMatch[1]), name: nameMatch[1], stream: streamMatch[1], useProxy: useProxyMatch ? useProxyMatch[1] === 'true' : false, status: statusMatch ? statusMatch[1] : 'ACTIVO' });
    }
  } catch (e) { console.warn('⚠️  Saltando objeto mal formado:', objStr.substring(0, 80)); }
}
console.log(`\n📊 Total de canales a probar: ${canales.length}\n`);
const resultado = { funcionan: [], caidos: [], proxyNecesario: [], directo: [] };
function probarConCurl(url) {
  try {
    const cmd = `curl -I -L --max-time 10 --connect-timeout 5 -s -o /dev/null -w "%{http_code}" "${url}"`;
    const codigo = execSync(cmd, { encoding: 'utf8', timeout: 15000 }).trim();
    return parseInt(codigo) || 0;
  } catch (e) { return 0; }
}
function determinarTipoServidor(url) {
  const directoServers = ['amagi.tv', 'cloudfront.net', 'bemtv.cn', 'bottledesk.net', 'jmp2.uk', 'ayitistream.com', 'nhl-firetv.amagi.tv', 'sportsgrid-plex.amagi.tv', 'streamhostingcdn.top', 'tubi.video', 'ftlly.com', 'otteravision.com'];
  const proxyServers = ['cdnlivetv.tv', '23.237.104.106', '38.252.215.33', '45.228.234.9', '138.59.177.78', '168.228.44.241', '181.224.255.210', '168.196.127.137', '50.7.120.34', '200.115.120.1', 'fonte.lista.luxe', 'tvsen3.aynaott.com', 'tvsen5.aynaott.com', 'tvsen6.aynaott.com', 'tvsen7.aynascope.net', '190.11.225.124', '190.83.2.182', '190.61.47.54', '41.205.93.154', '45.181.87.106'];
  for (const s of directoServers) { if (url.includes(s)) return 'DIRECTO'; }
  for (const s of proxyServers) { if (url.includes(s)) return 'PROXY'; }
  return 'UNKNOWN';
}
for (let i = 0; i < canales.length; i++) {
  const c = canales[i];
  const numero = i + 1;
  const proceso = `[${numero}/${canales.length}]`;
  console.log(`${proceso} Probando: ${c.name} ...`);
  console.log(`           URL: ${c.stream}`);
  const codigoHttp = probarConCurl(c.stream);
  const tipoServidor = determinarTipoServidor(c.stream);
  if (codigoHttp === 200 || codigoHttp === 301 || codigoHttp === 302 || codigoHttp === 206) {
    console.log(`           ✅ RESPONDE (HTTP ${codigoHttp}) - ${tipoServidor}`);
    resultado.funcionan.push({ ...c, httpStatus: codigoHttp, servidorDetectado: tipoServidor });
    if (tipoServidor === 'PROXY' || c.useProxy) { resultado.proxyNecesario.push({ ...c, httpStatus: codigoHttp }); } else { resultado.directo.push({ ...c, httpStatus: codigoHttp }); }
  } else if (codigoHttp === 403 || codigoHttp === 404) {
    console.log(`           ❌ CAIDO (HTTP ${codigoHttp})`);
    resultado.caidos.push({ ...c, httpStatus: codigoHttp });
  } else if (codigoHttp === 0) {
    console.log(`           ❌ CAIDO (Timeout / Sin respuesta)`);
    resultado.caidos.push({ ...c, httpStatus: null });
  } else {
    console.log(`           ⚠️  HTTP ${codigoHttp} - Revisar manualmente`);
    resultado.caidos.push({ ...c, httpStatus: codigoHttp });
  }
  if (i < canales.length - 1) { const start = Date.now(); while (Date.now() - start < 300) {} }
}

// Generar reporte
console.log('\n' + '='.repeat(60));
console.log('📋 REPORTE FINAL DE PRUEBAS');
console.log('='.repeat(60));
console.log(`✅ Funcionan: ${resultado.funcionan.length}`);
console.log(`❌ Caídos: ${resultado.caidos.length}`);
console.log(`🔄 Necesitan Proxy: ${resultado.proxyNecesario.length}`);
console.log(`🌐 Directo: ${resultado.directo.length}`);
console.log('\n--- CANALES CAÍDOS (se eliminarán) ---');
resultado.caidos.forEach(c => { console.log(`   ID ${c.id}: ${c.name} (HTTP ${c.httpStatus})`); });
console.log('\n--- CANALES QUE NECESITAN PROXY ---');
resultado.proxyNecesario.forEach(c => { console.log(`   ID ${c.id}: ${c.name} (HTTP ${c.httpStatus})`); });
console.log('\n--- CANALES DIRECTOS ---');
resultado.directo.forEach(c => { console.log(`   ID ${c.id}: ${c.name} (HTTP ${c.httpStatus})`); });
const canalesVivos = resultado.funcionan;
const canalesVivosIds = new Set(canalesVivos.map(c => c.id));
const lineasOriginales = channelsJsContent.split('\n');
const nuevasLineas = [];
let enArray = false;
for (let i = 0; i < lineasOriginales.length; i++) {
  const linea = lineasOriginales[i];
  if (linea.includes('export const channels = [')) { enArray = true; nuevasLineas.push(linea); continue; }
  if (enArray && linea.trim() === '];') { enArray = false; nuevasLineas.push(linea); continue; }
  if (enArray) {
    const idMatch = linea.match(/id:\s*(\d+)/);
    if (idMatch) { const id = parseInt(idMatch[1]); if (canalesVivosIds.has(id)) { nuevasLineas.push(linea); } else { nuevasLineas.push(`  // ELIMINADO (CAIDO): ${linea.trim()}`); } } else { nuevasLineas.push(linea); }
  } else { nuevasLineas.push(linea); }
}
const nuevoContenido = nuevasLineas.join('\n');
fs.writeFileSync(path.join(__dirname, 'channels.js'), nuevoContenido);
fs.writeFileSync(path.join(__dirname, 'canales-verificados.json'), JSON.stringify(resultado, null, 2));
console.log('\n✅ channels.js actualizado con solo canales vivos');
console.log('✅ canales-verificados.json guardado con detalles');
console.log('\n🏁 Prueba masiva completada.');
