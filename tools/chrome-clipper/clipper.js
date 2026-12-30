/* Persistent protocol. Restart never turns an ambiguous start into a second DOM read. */
(function (root) {
  class Clipper {
    constructor(io) { this.io = io; }
    async save(job) { await this.io.save(job); return job; }
    allowed(job) {
      try {
        const check = root.HANSETPrivacy.safeURL;
        check(job.url);
        for (const key of ['url', 'target_url', 'requested_url', 'final_url']) {
          if (job.reservation?.[key] != null) check(job.reservation[key]);
        }
        if (job.data?.final_url != null) check(job.data.final_url);
        for (const hops of [job.redirects, job.data?.redirects, job.reservation?.redirects]) {
          if (hops == null) continue;
          if (!Array.isArray(hops)) return false;
          for (const hop of hops) {
            if (typeof hop === 'string') check(hop);
            else {
              check(hop.url);
              for (const key of ['to', 'destination', 'location', 'final_url']) {
                if (key in hop) check(hop[key]);
              }
            }
          }
        }
        return true;
      } catch { return false; }
    }
    async deny(job) {
      const id = job.clip_id;
      for (const key of Object.keys(job)) delete job[key];
      job.state = 'policy_denied';
      try {
        await this.io.remove(id);
      } catch {
        // On a storage failure a later restart must still recheck before any delivery.
        await this.io.save({clip_id: id, state: job.state});
      }
      return job;
    }
    async deliver(job) {
      if (job.state === 'policy_denied') return job;
      if (!this.allowed(job)) return this.deny(job);
      if (!job.data) return job;
      let state;
      try {
        const {status, body} = await this.io.request('/result', {reservation: job.reservation, data: job.data});
        if (status === 200 && typeof body?.ack === 'string' && body.ack && body.ack === job.reservation.id
            && typeof body.record_id === 'string' && body.record_id && body.record_id === job.reservation.record_id) {
          state = 'acked';
        } else if (status === 409 && ['lease_expired_or_revoked', 'stale_generation'].includes(body?.reason)) {
          state = 'expired';
        } else {
          return job;
        }
        await this.io.remove(job.clip_id);
      } catch {
        return job;
      }
      return {state};
    }
    async start(job) {
      if (!this.allowed(job)) return this.deny(job);
      if (job.state !== 'intent') return this.resume(job);
      try {
        job.reservation = await this.io.request('/reserve', {clip_id: job.clip_id, url: job.url, document_id: job.document_id});
        if (!this.allowed(job)) return this.deny(job);
        job.state = 'reserved';
        await this.save(job);
        job.state = 'begin_requested';
        await this.save(job);
        job.reservation = await this.io.request('/begin', {reservation: job.reservation});
        // The durable marker precedes every actual DOM extraction.
        if (!this.allowed(job)) return this.deny(job);
        job.state = 'extracting';
        await this.save(job);
        job.data = await this.io.extract(job);
        job.state = 'ready';
        await this.save(job);
        return this.deliver(job);
      } catch (e) {
        if (job.state !== 'intent') job.state = 'uncertain';
        job.reason = e.message === 'offline' ? 'offline' : 'collection_stopped';
        await this.save(job);
        return job;
      }
    }
    async resume(job) {
      if (job.state === 'policy_denied') return job;
      if (!this.allowed(job)) return this.deny(job);
      if (job.state === 'ready') return this.deliver(job);
      if (['extracting', 'begin_requested', 'reserved', 'uncertain'].includes(job.state)) {
        // No automatic begin/extract, including when status says 'running'.
        job.state = 'uncertain';
        try { await this.io.request('/revoke', {reservation: job.reservation}); } catch { /* retain checkpoint */ }
        await this.save(job);
      }
      return job;
    }
  }
  root.HANSETClipper = Clipper;
  if (typeof module !== 'undefined') module.exports = Clipper;
})(globalThis);
