"""Reads just enough of a .class file for the sided checks: names, supertypes, member descriptors, annotations and every class it refers to."""
import re
import struct

DESC = re.compile(r"L([^;<]+);")


class ClassFile:
    def __init__(self, data, rename=None):
        self.data = data
        if data[:4] != b"\xca\xfe\xba\xbe":
            raise ValueError("not a class file")
        n = struct.unpack_from(">H", data, 8)[0]
        pool, at, i = [None] * n, 10, 1
        while i < n:
            tag = data[at]
            if tag == 1:
                size = struct.unpack_from(">H", data, at + 1)[0]
                pool[i] = (1, data[at + 3:at + 3 + size].decode("utf-8", "replace"))
                at += 3 + size
            elif tag in (7, 8, 16, 19, 20):
                pool[i] = (tag, struct.unpack_from(">H", data, at + 1)[0])
                at += 3
            elif tag == 15:
                at += 4
            elif tag in (3, 4):
                pool[i] = (tag, struct.unpack_from(">i", data, at + 1)[0])
                at += 5
            elif tag in (9, 10, 11, 12, 17, 18):
                pool[i] = (tag, *struct.unpack_from(">HH", data, at + 1))
                at += 5
            elif tag in (5, 6):
                at += 9
                i += 1
            else:
                raise ValueError(f"unknown constant {tag}")
            i += 1
        if rename:
            pool = [(1, rename(e[1])) if e and e[0] == 1 else e for e in pool]
        self.pool = pool
        self.access, this, sup, count = struct.unpack_from(">HHHH", data, at)
        at += 8
        self.name = self.class_at(this)
        self.supers = [self.class_at(sup)] if sup else []
        for _ in range(count):
            self.supers.append(self.class_at(struct.unpack_from(">H", data, at)[0]))
            at += 2
        self.members, self.annotations = [], []  # members: (kind, name, descriptor, annotations, public)
        for kind in ("field", "method"):
            count = struct.unpack_from(">H", data, at)[0]
            at += 2
            for _ in range(count):
                flags, name, desc = struct.unpack_from(">HHH", data, at)
                at, notes = self.attributes(at + 6)
                self.members.append((kind, self.text(name), self.text(desc), notes, bool(flags & 1)))
        at, self.annotations = self.attributes(at)

    def text(self, i):
        return self.pool[i][1]

    def class_at(self, i):
        return self.text(self.pool[i][1])

    def attributes(self, at):
        count = struct.unpack_from(">H", self.data, at)[0]
        at += 2
        notes = []
        for _ in range(count):
            name, size = struct.unpack_from(">HI", self.data, at)
            at += 6
            if self.text(name) in ("RuntimeVisibleAnnotations", "RuntimeInvisibleAnnotations"):
                n, p = struct.unpack_from(">H", self.data, at)[0], at + 2
                for _ in range(n):
                    p, note = self.annotation(p)
                    notes.append(note)
            at += size
        return at, notes

    def annotation(self, at):
        kind, pairs = struct.unpack_from(">HH", self.data, at)
        at += 4
        values = {}
        for _ in range(pairs):
            name = struct.unpack_from(">H", self.data, at)[0]
            at, values[self.text(name)] = self.element(at + 2)
        return at, (self.text(kind)[1:-1], values)

    def element(self, at):
        tag = chr(self.data[at])
        at += 1
        if tag == "e":
            _, const = struct.unpack_from(">HH", self.data, at)
            return at + 4, self.text(const)
        if tag == "@":
            return self.annotation(at)
        if tag == "[":
            n = struct.unpack_from(">H", self.data, at)[0]
            at += 2
            out = []
            for _ in range(n):
                at, v = self.element(at)
                out.append(v)
            return at, out
        entry = self.pool[struct.unpack_from(">H", self.data, at)[0]]
        return at + 2, entry[1] if entry else None

    def refs(self):
        """Every class named by the constant pool, arrays unwrapped."""
        out = set()
        for entry in self.pool:
            if entry and entry[0] == 7:
                name = self.text(entry[1])
                out.update(DESC.findall(name) if name.startswith("[") else [name])
        return out

    def calls(self):
        """(owner, member name, descriptor) of every field and method this class uses."""
        for entry in self.pool:
            if entry and entry[0] in (9, 10, 11):
                nat = self.pool[entry[2]]
                yield self.class_at(entry[1]), self.text(nat[1]), self.text(nat[2])
