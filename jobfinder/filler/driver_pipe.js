'use strict';
// Loaded into Playwright's driver process only. Each worker thread has a driver of its own, and every driver hears
// about every tab of the bot's Chrome. A driver writes to its Python thread through a pipe, and on Windows that write
// blocks once the pipe is full. A thread that is not inside a Playwright call (idle with nothing to take, waiting for
// a mailed code, a lock or the model) reads nothing, so its driver froze, and Chrome held every new tab and
// cross-site frame until the frozen driver had let it go: other workers' postings "did not load in 45 s and no other
// page loads either". Here the output is queued and written off the main loop, in order, so the driver keeps
// answering Chrome while its thread is away. The thread reads the backlog when it comes back.
if (process.argv.includes('run-driver')) {
  const fs = require('fs');
  const where = process.env.JF_DRIVER_LOG;
  if (where) {
    const site = s => String(s).replace(/(https?:\/\/[^\/\s'"]+)[^\s'"]*/g, '$1/...');
    let why = '';
    process.on('uncaughtExceptionMonitor', (err, origin) => {
      why = `${origin}: ${site((err && err.stack) || err).slice(0, 1500)}`;
    });
    process.on('exit', code => {
      if (!code && !why) return;                        // a connection closed by its worker: nothing to say
      try {
        const mb = Math.round(process.memoryUsage().rss / 1048576);
        fs.appendFileSync(where, `${new Date().toISOString()} driver ${process.pid} ended with code ${code}, ` +
                                 `${mb} MB in use${why ? ', after ' + why : ''}\n`);
      } catch (e) { /* the note is never worth an error */ }
    });
  }
  let queue = [];
  let busy = false;
  const send = (data, off) => {
    fs.write(1, data, off, data.length - off, null, (err, n) => {
      if (err && err.code !== 'EAGAIN') { busy = false; queue = []; return; }   // the Python side is gone
      const done = off + (n || 0);
      if (done < data.length) { setImmediate(send, data, done); return; }
      busy = false;
      next();
    });
  };
  const next = () => {
    if (busy || !queue.length) return;
    busy = true;
    const data = queue.length === 1 ? queue[0] : Buffer.concat(queue);
    queue = [];
    send(data, 0);
  };
  process.stdout.write = (chunk, encoding, callback) => {
    queue.push(Buffer.from(chunk, typeof encoding === 'string' ? encoding : undefined));
    next();
    const done = typeof encoding === 'function' ? encoding : callback;
    if (done) setImmediate(done);
    return true;
  };
}
