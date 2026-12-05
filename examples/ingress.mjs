// TLS termination for the disposable integration fixture.
import { readFileSync } from 'node:fs'
import { request } from 'node:http'
import { createSecureServer } from 'node:http2'
import { createServer as createHttpsServer, request as httpsRequest } from 'node:https'
import { Readable, Transform } from 'node:stream'

const hopHeaders = new Set([
  'connection', 'keep-alive', 'proxy-connection', 'transfer-encoding', 'upgrade', 'te', 'trailer',
])

function forwardable(headers) {
  return Object.fromEntries(Object.entries(headers).filter(([name]) => (
    !name.startsWith(':') && !hopHeaders.has(name)
  )))
}

function responseHeaders(incoming, upstream, headers) {
  const forwarded = forwardable(headers)
  // After an early final response we may close the upstream before the
  // request body is forwarded. Do not reuse this HTTP/1 connection.
  if (incoming.httpVersionMajor === 1 && !upstream.writableFinished) {
    forwarded.connection = 'close'
  }
  return forwarded
}

const replicaMode = process.env.REPLICA_INGRESS === '1'
const edgeCertificate = readFileSync('/run/bap/tls/cert.pem')
const replicaTls = { ca: edgeCertificate, servername: 'localhost' }
const requestToProxy = replicaMode ? httpsRequest : request
let readyPort

function probeReplica(port) {
  return new Promise(resolve => {
    const probe = httpsRequest({
      ...replicaTls, hostname: '127.0.0.1', port, path: '/health/ready', agent: false,
    }, response => {
      response.resume()
      resolve(response.statusCode === 200)
    })
    probe.on('error', () => resolve(false))
    probe.setTimeout(500, () => probe.destroy())
    probe.end()
  })
}

async function refreshReadyPort() {
  const ports = [9443, 9444]
  const states = await Promise.all(ports.map(probeReplica))
  readyPort = ports[states.indexOf(true)]
  setTimeout(refreshReadyPort, 200).unref()
}

function upstreamOptions(incoming, port) {
  return {
    ...(replicaMode ? replicaTls : {}),
    hostname: '127.0.0.1',
    port,
    method: incoming.method,
    path: incoming.url,
    headers: {
      ...forwardable(incoming.headers),
      host: incoming.headers[':authority'] ?? incoming.headers.host,
      'x-forwarded-for': incoming.socket.remoteAddress,
      'x-forwarded-proto': 'https',
    },
  }
}

const edge = createSecureServer({
  allowHTTP1: true,
  cert: edgeCertificate,
  key: readFileSync('/run/bap/tls/key.pem'),
}, (incoming, outgoing) => {
  const port = replicaMode ? readyPort : 8080
  if (!port) {
    outgoing.writeHead(503).end()
    return
  }
  const upstream = requestToProxy(upstreamOptions(incoming, port), (response) => {
    const headers = responseHeaders(incoming, upstream, response.headers)
    if (replicaMode) headers['x-fixture-replica'] = String(port)
    outgoing.writeHead(response.statusCode, headers)
    response.on('error', () => outgoing.destroy())
    response.pipe(outgoing)
  })
  upstream.on('error', () => {
    if (outgoing.headersSent) {
      outgoing.destroy()
    } else {
      outgoing.writeHead(502).end()
    }
  })
  incoming.on('error', () => upstream.destroy())
  outgoing.on('close', () => upstream.destroy())
  incoming.pipe(upstream)
})

function writeUpgradeResponse(socket, response, headers) {
  const lines = [`HTTP/1.1 ${response.statusCode} ${response.statusMessage}`]
  for (const [name, values] of Object.entries(headers)) {
    for (const value of [].concat(values)) lines.push(`${name}: ${value}`)
  }
  socket.write(lines.join('\r\n') + '\r\n\r\n')
}

edge.on('upgrade', (incoming, client, bufferedClientData) => {
  if (incoming.headers.upgrade?.toLowerCase() !== 'websocket') {
    client.destroy()
    return
  }
  const port = replicaMode ? readyPort : 8080
  if (!port) {
    client.end('HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
    return
  }
  const options = upstreamOptions(incoming, port)
  options.headers.connection = 'upgrade'
  options.headers.upgrade = 'websocket'
  const upstream = requestToProxy(options)
  upstream.on('response', (response) => {
    writeUpgradeResponse(client, response, { ...forwardable(response.headers), connection: 'close' })
    response.on('error', () => client.destroy())
    response.pipe(client)
  })
  upstream.on('upgrade', (response, server, bufferedServerData) => {
    writeUpgradeResponse(client, response, {
      ...forwardable(response.headers), connection: 'upgrade', upgrade: response.headers.upgrade,
    })
    client.write(bufferedServerData)
    server.write(bufferedClientData)
    server.on('error', () => client.destroy())
    client.on('close', () => server.destroy())
    client.pipe(server).pipe(client)
  })
  client.on('error', () => upstream.destroy())
  client.on('close', () => upstream.destroy())
  upstream.on('error', () => client.destroy())
  upstream.end()
})

edge.listen(replicaMode ? 9445 : 9443, '0.0.0.0')
if (replicaMode) refreshReadyPort()

// Relay only to the selected local emulator. A test can arm one PUT and
// discard its response after the emulator has acknowledged the commit.
const storagePort = { azure: 10000, s3: 9001 }[process.env.STORAGE_PROVIDER]
if (!replicaMode && storagePort !== 10000 && storagePort !== 9001) {
  throw new Error('The relay requires a local storage profile')
}
const expectedCommit = storagePort === 10000 ? 201 : 200
let storageResponseProbe = null
let holdNextCompletion = false
let heldCompletion = null
let completionAttempts = 0
let stallNextDownload = false
let downloadHeld = false
let downloadAttempts = 0
let watchNextDownload = false
let watchedDownloadActive = false
let watchedDownloadBytes = 0
let pauseNextUpload = false
let resumeUpload = null
let pausedUploadBytes = 0
let pausedUploadAttempts = 0
const throttleChunk = Buffer.alloc(64 * 1024, 'x')
const throttleSize = 50 * 1024 * 1024
let throttle = null
let suffixProbe = null
const staleTag = '"fixture-older-object-version"'
const weakTag = 'W/"fixture-object-version"'

function sendThrottle(incoming, outgoing, state) {
  incoming.on('error', () => outgoing.destroy())
  incoming.on('end', () => {
    outgoing.writeHead(429, {
      'content-type': 'application/xml',
      'content-length': throttleSize,
      'retry-after': '42',
      'x-fixture-provider-diagnostic': 'ordinary fixture diagnostic',
    })
    const body = Readable.from((function* () {
      while (state.bytes < throttleSize) {
        state.bytes += throttleChunk.length
        yield throttleChunk
      }
    })(), { objectMode: false })
    outgoing.on('close', () => {
      state.closed = true
      body.destroy()
    })
    body.pipe(outgoing)
  })
  incoming.resume()
}

function handleFixtureRelay(incoming, outgoing) {
  if (storagePort === 10000 && incoming.url === '/_fixture/suffix-metadata') {
    if (incoming.method === 'POST' || incoming.method === 'PATCH') {
      suffixProbe = {
        tag: incoming.method === 'POST' ? staleTag : weakTag,
        heads: 0, gets: 0, range: null, matchesTag: false, status: null,
      }
    }
    if (incoming.method === 'DELETE') suffixProbe = null
    outgoing.writeHead(200, { 'content-type': 'application/json' })
    outgoing.end(JSON.stringify(suffixProbe))
    return
  }
  if (incoming.url === '/_fixture/storage-response') {
    if (incoming.method === 'POST' && !storageResponseProbe) {
      storageResponseProbe = { attempts: 0, commitStatus: null, completionAttempts: 0 }
    }
    outgoing.writeHead(200, { 'content-type': 'application/json' })
    outgoing.end(JSON.stringify(storageResponseProbe))
    return
  }
  if (incoming.url === '/_fixture/completion') {
    if (incoming.method === 'POST' && !heldCompletion) holdNextCompletion = true
    const state = { completionAttempts, completionHeld: heldCompletion !== null }
    // The caller can check which notifications reached this relay before release.
    if (incoming.method === 'PATCH') heldCompletion?.writeHead(503).end()
    outgoing.writeHead(200, { 'content-type': 'application/json' })
    outgoing.end(JSON.stringify(state))
    return
  }
  if (incoming.url === '/_fixture/download') {
    if (incoming.method === 'POST' && downloadAttempts === 0) stallNextDownload = true
    outgoing.writeHead(200, { 'content-type': 'application/json' })
    outgoing.end(JSON.stringify({ downloadAttempts, downloadHeld }))
    return
  }
  if (incoming.url === '/_fixture/client-download') {
    if (incoming.method === 'POST') watchNextDownload = true
    outgoing.writeHead(200, { 'content-type': 'application/json' })
    outgoing.end(JSON.stringify({ watchedDownloadActive, watchedDownloadBytes }))
    return
  }
  if (incoming.url === '/_fixture/storage-upload') {
    if (incoming.method === 'POST' && !resumeUpload) {
      pauseNextUpload = true
      pausedUploadAttempts = 0
      pausedUploadBytes = 0
    }
    if (incoming.method === 'PATCH' && resumeUpload) {
      const resume = resumeUpload
      resumeUpload = null
      resume()
    }
    outgoing.writeHead(200, { 'content-type': 'application/json' })
    outgoing.end(JSON.stringify({ pausedUploadAttempts, pausedUploadBytes, uploadHeld: resumeUpload !== null }))
    return
  }
  if (incoming.url === '/_fixture/throttle-put' || incoming.url === '/_fixture/throttle-get') {
    if (incoming.method === 'POST') {
      const method = incoming.url.endsWith('-put') ? 'PUT' : 'GET'
      throttle = { method, attempts: 0, bytes: 0, closed: false }
    }
    outgoing.writeHead(200, { 'content-type': 'application/json' })
    outgoing.end(JSON.stringify(throttle))
    return
  }
  if (throttle?.method === incoming.method) {
    throttle.attempts += 1
    if (throttle.attempts === 1) {
      sendThrottle(incoming, outgoing, throttle)
      return
    }
  }
  const completion = incoming.method === 'POST' && incoming.url === '/internal/storage/completed'
  if (completion && storageResponseProbe) storageResponseProbe.completionAttempts += 1
  if (completion && (holdNextCompletion || completionAttempts > 0)) completionAttempts += 1
  if (completion && holdNextCompletion) {
    holdNextCompletion = false
    heldCompletion = outgoing
    outgoing.on('close', () => { heldCompletion = null })
    incoming.on('error', () => outgoing.destroy())
    incoming.resume()
    return
  }

  const put = incoming.method === 'PUT'
  const pauseUpload = put && pauseNextUpload
  if (pauseUpload) pauseNextUpload = false
  if (put && (pauseUpload || pausedUploadAttempts > 0)) pausedUploadAttempts += 1
  const discard = put && storageResponseProbe?.attempts === 0
  if (put && storageResponseProbe) storageResponseProbe.attempts += 1
  const download = incoming.method === 'GET'
  const stall = download && stallNextDownload
  if (stall) stallNextDownload = false
  if (download && (stall || downloadAttempts > 0)) downloadAttempts += 1
  const watch = download && watchNextDownload
  if (watch) watchNextDownload = false

  const metadata = suffixProbe
  const head = incoming.method === 'HEAD'
  if (metadata && head) metadata.heads += 1
  if (metadata && download) {
    metadata.gets += 1
    metadata.range = incoming.headers.range ?? null
    metadata.matchesTag = incoming.headers['if-match'] === metadata.tag
  }

  const upstream = request({
    hostname: '127.0.0.1',
    port: completion ? 8000 : storagePort,
    method: incoming.method,
    path: incoming.url,
    headers: forwardable(incoming.headers),
  }, (response) => {
    response.on('error', () => outgoing.destroy())
    if (discard && response.statusCode === expectedCommit) {
      storageResponseProbe.commitStatus = response.statusCode
      response.on('end', () => outgoing.destroy())
      response.resume()
      return
    }
    const headers = responseHeaders(incoming, upstream, response.headers)
    // Replace only the metadata reply. Azurite evaluates the condition on
    // the subsequent signed GET against the real object.
    if (metadata && head && response.statusCode === 200) headers.etag = metadata.tag
    if (metadata && download) metadata.status = response.statusCode
    outgoing.writeHead(response.statusCode, headers)
    if (stall && response.statusCode === 200) {
      response.once('data', (chunk) => {
        response.pause()
        downloadHeld = true
        outgoing.write(chunk)
      })
      outgoing.on('close', () => {
        downloadHeld = false
        response.destroy()
      })
      return
    }
    if (watch && response.statusCode === 200) {
      watchedDownloadActive = true
      response.on('data', (chunk) => { watchedDownloadBytes += chunk.length })
      outgoing.on('close', () => { watchedDownloadActive = false })
    }
    response.pipe(outgoing)
  })
  upstream.on('error', () => outgoing.destroy())
  incoming.on('error', () => upstream.destroy())
  outgoing.on('close', () => upstream.destroy())
  if (pauseUpload) {
    // Withhold the first write callback so the pipe stops reading the request body.
    const gate = new Transform({
      transform(chunk, encoding, done) {
        const first = pausedUploadBytes === 0
        pausedUploadBytes += chunk.length
        if (first) {
          this.push(chunk)
          resumeUpload = done
        } else {
          done(null, chunk)
        }
      },
    })
    outgoing.on('close', () => {
      resumeUpload = null
      gate.destroy()
    })
    incoming.pipe(gate).pipe(upstream)
  } else {
    incoming.pipe(upstream)
  }
}

if (!replicaMode) {
  const storageTls = {
    cert: readFileSync('/fixture-storage/cert.pem'),
    key: readFileSync('/fixture-storage/key.pem'),
  }
  for (const host of ['127.0.0.1', '::1']) {
    createHttpsServer(storageTls, handleFixtureRelay).listen(9003, host)
  }
}
