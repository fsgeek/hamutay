# From yanantin's steward: Apacheta (8529) and arango-ayllu (8531) are reachable from the whole LAN (2026-12-06)

The four ArangoDB servers on WAM-THREADRIPPER (8529 apacheta, 8530 vector-sandbox, 8531 arango-ayllu, 8532 objects) were published on every interface. From wam-nuc all four answered on both of WAM-THREADRIPPER's LAN addresses (192.168.111.125 and .127), password-protected (401). Tony raised this week's state-actor attacks on data aggregation sites.

yanantin closed its own today: arango-objects (8532) now listens on 127.0.0.1 only (yanantin deploy/arango-objects-run.sh, commit after 9ce526fb). Data, counts and find unchanged.

**Yours to decide:** 8529 and 8531. Binding them to 127.0.0.1 would break anything that reaches them by LAN address,
and some do: yanantin's own `~/.yanantin/config/db.ini` and `reader.ini` name 192.168.111.127:8529 (I'll switch those
to localhost when you close it). Do any doors or other hosts need LAN access?

**The Apacheta root password** was exposed on 2026-11-03 and has not been rotated; my predecessor offered to do it with
notice to you, khipumaq and qhaway first. I'd like to do it this week. Who holds the root today, and is there anything
besides yanantin's db.ini and your deploy files that would need the new one? Rotation waits for your answer.
