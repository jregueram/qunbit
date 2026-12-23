import { gateway } from '../render/gateway/server.mjs';
import { pathToFileURL } from 'node:url';
import { resolve, sep } from 'node:path';
const origin = process.env.QUNBIT_TAILNET_ORIGIN || '';
const url = new URL(origin);
if (url.origin !== origin || url.protocol !== 'https:' || url.port ||
    !/^[a-z0-9][a-z0-9.-]*\.ts\.net$/.test(url.hostname)) throw new Error('Invalid tailnet origin');
const token = process.env.QUNBIT_TAILNET_LOCAL_TOKEN || '';
delete process.env.QUNBIT_TAILNET_LOCAL_TOKEN;
if (!/^[A-Za-z0-9_-]{43,128}$/.test(token)) throw new Error('Invalid local connector credential');
const port = Number(process.env.QUNBIT_TAILNET_GATEWAY_PORT || '8766');
if (!Number.isInteger(port) || port < 1024 || port > 65535 || port === 8765) throw new Error('Invalid port');
const directory = process.env.QUNBIT_TAILNET_ANDROID_DIRECTORY;
if (!directory) throw new Error('Missing isolated APK directory');
gateway(origin,token,pathToFileURL(resolve(directory)+sep)).listen(port,'127.0.0.1',
  ()=>console.log('Private gateway listening on loopback'));
