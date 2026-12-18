# Wallet stub for an offline run

The stand answers the server side. A run also needs a wallet on the page side; without one the page
picks the QR path and never reaches the transport. Open the console of the page served by the stand and
paste one of the stubs below **before** pressing **Continue**. Both are passive: they answer account and
chain requests, sign whatever the page sends back, and touch nothing else.

The stub is announced through the provider event the page listens for, and the wallet card appears in
the picker as `DETECTED`. Pick TRON under **Choose a network**, then the card under **Choose a wallet**.

```js
// TRON stub
const SIG = 'ab'.repeat(65);
const ADDR = 'TQrY8tryz9bCwGEvJgFvCeYhFLtcxiq3RR';
const ALPH = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
const hex = (s => { let n = 0n; for (const c of s) n = n * 58n + BigInt(ALPH.indexOf(c)); return n.toString(16).padStart(50, '0'); })(ADDR).slice(0, 42);
const tronWeb = {
  isTronLink: true, ready: true,
  fullNode: {host: 'https://api.trongrid.io'},
  solidityNode: {host: 'https://api.trongrid.io'},
  eventServer: {host: 'https://api.trongrid.io'},
  defaultAddress: {base58: ADDR, hex},
  address: {toHex: a => a === ADDR ? hex : a,
            fromHex: h => String(h).replace(/^0x/i, '').toLowerCase() === hex ? ADDR : h},
  trx: {sign: async tx => ({...tx, signature: [SIG]}),
        signMessageV2: async () => '0x' + SIG,
        getBlockByNumber: async () => null},
};
window.tronLink = {
  isTronLink: true, tronWeb, address: tronWeb.address,
  request: async ({method}) => {
    if (method === 'eth_requestAccounts' || method === 'eth_accounts') return [ADDR];
    if (method === 'tron_requestAccounts') return {code: 200};
    if (method === 'eth_chainId') return '0x2b6653dc';
    throw new Error('unsupported ' + method);
  },
};
const icon = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';
window.dispatchEvent(new CustomEvent('TIP6963:announceProvider', {detail: {
  info: {uuid: '350670db-1900-4000-8000-000000000001', name: 'TronLink',
         icon: 'data:image/png;base64,' + icon, rdns: 'org.tronlink.www'},
  provider: window.tronLink}}));
```

Points worth knowing, all learned by running it:

- the identity message is signed through `tronWeb.trx.signMessageV2` and must answer 130 hex characters;
  a `0x` prefix is tolerated there but not in the transaction signature, which must be 130 plain hex;
- the page compares the transaction owner with the connected address through
  `tronWeb.address.toHex`/`fromHex`, so the address helpers are required, not decorative;
- `tronWeb.fullNode` must be an object with a `host` field: the chain is derived from that host;
- the wallet card is skipped when the icon is `image/svg+xml` — only `png`, `jpeg`, `webp` and `gif`
  data URIs pass the icon check;
- an EVM leg also works: answer `eth_accounts`, `eth_chainId` and `personal_sign` the same way, then
  serve an `evm` command (`s5-personal-sign-as-approve`).
