const { execFileSync } = require('child_process');
const path = require('path');
const VintiredClient = require('./vintired-client.js');
(async () => {
  const apiRoot = path.join(__dirname, '..');
  const python = path.join(apiRoot, '.venv', 'Scripts', 'python.exe');
  const token = execFileSync(python, [path.join(apiRoot, 'scripts', 'desktop_token.py')], {
    encoding: 'utf8',
  }).trim();
  const api = new VintiredClient({ token });
  const account = await api.account();
  console.log('account', account.state, account.features.length);
  const listings = await api.listings({ limit: 2 });
  console.log('listings', listings.items.length, listings.items.map(x => x.id));
  const conversations = await api.conversations({ limit: 2 });
  console.log('conversations', conversations.items.length);
})().catch((error) => { console.error(error); process.exit(1); });
