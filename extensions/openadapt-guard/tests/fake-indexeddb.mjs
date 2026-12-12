/**
 * A minimal in-memory IndexedDB for headless tests: open with an upgrade, one
 * object store per name, and get/put/add requests in transactions that fire
 * their events asynchronously, as a browser does. Values are stored with
 * structuredClone, so a CryptoKey round-trips as it does in a browser.
 * One factory is one browser profile: reuse it to model a reload.
 */

function domError(name, message) {
  const err = new Error(message);
  err.name = name;
  return err;
}

function fire(target, type) {
  setTimeout(() => target[`on${type}`]?.({ target }), 0);
}

export function createFakeIndexedDB() {
  const databases = new Map();

  function makeDb(name) {
    const stores = databases.get(name).stores;
    return {
      name,
      createObjectStore(storeName) {
        stores.set(storeName, new Map());
      },
      close() {},
      transaction(storeName, mode = "readonly") {
        if (!stores.has(storeName)) {
          throw domError("NotFoundError", `No object store named ${storeName}.`);
        }
        const tx = { error: null, mode };
        let pending = 0;
        let failed = false;
        const settle = () => {
          pending -= 1;
          if (pending === 0) fire(tx, failed ? "abort" : "complete");
        };
        const request = (run) => {
          const req = { result: undefined, error: null };
          pending += 1;
          setTimeout(() => {
            try {
              req.result = run();
              req.onsuccess?.({ target: req });
            } catch (err) {
              req.error = err;
              tx.error = err;
              failed = true;
              req.onerror?.({ target: req });
              tx.onerror?.({ target: tx });
            }
            settle();
          }, 0);
          return req;
        };
        const data = stores.get(storeName);
        const write = () => {
          if (mode !== "readwrite") {
            throw domError("ReadOnlyError", "The transaction is read-only.");
          }
        };
        tx.objectStore = () => ({
          get: (key) =>
            request(() => (data.has(key) ? structuredClone(data.get(key)) : undefined)),
          put(value, key) {
            write();
            return request(() => {
              data.set(key, structuredClone(value));
              return key;
            });
          },
          add(value, key) {
            write();
            return request(() => {
              if (data.has(key)) throw domError("ConstraintError", "Key already exists.");
              data.set(key, structuredClone(value));
              return key;
            });
          },
        });
        return tx;
      },
    };
  }

  return {
    databases,
    open(name, version = 1) {
      const req = { result: undefined, error: null };
      setTimeout(() => {
        const existing = databases.get(name);
        req.result = existing ? makeDb(name) : null;
        if (!existing || existing.version < version) {
          if (!existing) databases.set(name, { version, stores: new Map() });
          databases.get(name).version = version;
          req.result = makeDb(name);
          req.onupgradeneeded?.({ target: req });
        }
        req.onsuccess?.({ target: req });
      }, 0);
      return req;
    },
  };
}
