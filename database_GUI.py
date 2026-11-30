from database_classes import *
from database_lock import DatabaseFileLock, atomic_write_json, file_fingerprint
from id_policy import (
    MAX_ID_TOTAL_LENGTH,
    MIN_ID_TOTAL_LENGTH,
    collision_probability,
    generate_unique_id,
    recommend_total_length,
    validate_id_total_length,
)
from datetime import datetime
import colorsys
import threading
import os
import sys
import traceback
import tkinter as tk

# -------- GUI + Tree persistence utilities --------

from database_classes import BASE_DIR
TREE_STORAGE_DIR = os.path.join(BASE_DIR, "databases")
os.makedirs(TREE_STORAGE_DIR, exist_ok=True)

def _get_project_candidate_dirs():
    dirs = [TREE_STORAGE_DIR]
    repo_db = os.path.abspath(os.path.join(BASE_DIR, "..", "..", "databases"))
    if os.path.isdir(repo_db) and repo_db not in dirs:
        dirs.append(repo_db)
    parent_db = os.path.abspath(os.path.join(BASE_DIR, "..", "databases"))
    if os.path.isdir(parent_db) and parent_db not in dirs:
        dirs.append(parent_db)
    return dirs

def resolve_project_file(project_name):
    """
    Locates a database JSON file by direct path, project name, filename,
    or root sample_system name across known storage directories.
    """
    if not project_name:
        return None
    # 1. Direct path or file check (absolute or relative to current working directory)
    if os.path.isfile(project_name):
        return os.path.abspath(project_name)

    candidate_dirs = _get_project_candidate_dirs()

    # 2. Check each candidate directory directly with and without .json extension
    for c_dir in candidate_dirs:
        candidate = os.path.join(c_dir, project_name)
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
        if not project_name.lower().endswith(".json"):
            candidate_json = os.path.join(c_dir, f"{project_name}.json")
            if os.path.isfile(candidate_json):
                return os.path.abspath(candidate_json)

    # 3. Recursive search in candidate directories for matching file basename (case-insensitive)
    for c_dir in candidate_dirs:
        for root_dir, _, files in os.walk(c_dir):
            for f in files:
                if not f.lower().endswith(".json"):
                    continue
                base = os.path.splitext(f)[0]
                if f.lower() == project_name.lower() or base.lower() == project_name.lower():
                    return os.path.abspath(os.path.join(root_dir, f))

    # 4. Search inside json files for matching root sample_system tag
    for c_dir in candidate_dirs:
        for root_dir, _, files in os.walk(c_dir):
            for f in files:
                if not f.lower().endswith(".json"):
                    continue
                path = os.path.join(root_dir, f)
                try:
                    with open(path, "r", encoding="utf-8") as jf:
                        data = json.load(jf)
                    sample_sys = data.get("root", {}).get("sample_system", "")
                    if sample_sys and str(sample_sys).strip().lower() == str(project_name).strip().lower():
                        return os.path.abspath(path)
                except Exception:
                    pass

    return None

def find_project_file_by_hexcode(hexcode):
    """
    Searches project JSON files in storage directories for any node or root matching the hexcode/ID.
    """
    if not hexcode:
        return None
    clean_hex = str(hexcode).strip().lower()
    candidate_dirs = _get_project_candidate_dirs()
    for c_dir in candidate_dirs:
        for root_dir, _, files in os.walk(c_dir):
            for f in files:
                if not f.lower().endswith(".json"):
                    continue
                path = os.path.join(root_dir, f)
                try:
                    with open(path, "r", encoding="utf-8") as jf:
                        data = json.load(jf)
                    if str(data.get("root", {}).get("id", "")).strip().lower() == clean_hex:
                        return os.path.abspath(path)
                    for n in data.get("nodes", []):
                        if str(n.get("id", "")).strip().lower() == clean_hex:
                            return os.path.abspath(path)
                except Exception:
                    pass
    return None


# ---------- Icon handling & Toplevel defaults ----------

def get_app_icon_path():
    icon_path = os.path.join(BASE_DIR, "db.ico")
    if not os.path.exists(icon_path) and hasattr(sys, "_MEIPASS"):
        icon_path = os.path.join(sys._MEIPASS, "db.ico")
    return icon_path

_orig_toplevel_init = tk.Toplevel.__init__
def _custom_toplevel_init(self, *args, **kwargs):
    _orig_toplevel_init(self, *args, **kwargs)
    try:
        icon_path = get_app_icon_path()
        if os.path.exists(icon_path):
            self.iconbitmap(icon_path)
    except Exception:
        pass
tk.Toplevel.__init__ = _custom_toplevel_init

# ---------- Reflection / dynamic class discovery ----------

def get_sample_classes():
    current_globals = globals()
    base = current_globals.get("Sample")
    if base is None:
        return {}
    result = {}
    for name, obj in current_globals.items():
        if inspect.isclass(obj) and issubclass(obj, base) and obj is not base:
            result[name] = obj
    return result


# ---------- Permitted children resolution ----------

def resolve_permitted_children(sample_obj):
    out = []
    pcs = getattr(sample_obj, "permitted_children", [])
    for c in pcs:
        if inspect.isclass(c):
            out.append(c.__name__)
        else:
            out.append(str(c))
    return sorted(out, key=lambda s: s.lower())

# ---------- Serialization ----------

def serialize_tree(tree, filename, sort_mode=None):
    ''' Save a tree to JSON file '''
    data = {}
    nodes = []
    for n in tree.all_nodes_itr():
        if n.tag == "SYSTEM":
            data["root"] = {
                "id": n.identifier,
                "sample_system": n.data.get("Sample_System"),
                "sort_mode": sort_mode or n.data.get("sort_mode", "none")
            }
        else:
            obj = n.data["obj"]
            nodes.append({
                "id": n.identifier,
                "parent": tree.parent(n.identifier).identifier if tree.parent(n.identifier) else None,
                "class": obj.__class__.__name__,
                "id": obj.id,
                "entry_created_date": obj.entry_created_date,
                "properties": obj.properties
            })
    data["nodes"] = nodes
    return atomic_write_json(filename, data, indent=2)

def get_class_schema(class_name):
    try:
        schema = load_database_structure()
        cls_schema = schema.get(class_name, {"required": [], "custom": []})
        return cls_schema.get("required", []), cls_schema.get("custom", [])
    except Exception:
        return [], []

def deserialize_tree(filename):
    ''' Load a tree from JSON file '''
    with open(filename, "r", encoding="utf-8") as f:
        data = json.load(f)
    tree = treelib.Tree()
    root_id = data["root"]["id"]
    sort_mode = data["root"].get("sort_mode", "none")
    tree.create_node(tag="SYSTEM", identifier=root_id, data={"Sample_System": data["root"]["sample_system"], "sort_mode": sort_mode})
    classes = get_sample_classes()
    # Temporarily suppress key logging to avoid duplicates on load
    for node_spec in data["nodes"]:
        cls_name = node_spec["class"]
        cls = classes.get(cls_name)
        if cls is None:
            continue
        original_log = cls.log_keys
        cls.log_keys = lambda *args, **kwargs: None
        obj = cls(**deepcopy(node_spec["properties"]))
        cls.log_keys = original_log
        # Override immutable fields
        obj._id = node_spec["id"]
        obj._entry_created_date = node_spec["entry_created_date"]
        tree.create_node(tag=cls_name,
                         identifier=obj.id,
                         parent=node_spec["parent"],
                         data={"obj": obj})
    return tree

# ---------- Utility to build kwargs via dialog ----------

class PropertyEditor(tk.Toplevel):
    BLANK_PROPERTY_KEY = ""
    NEW_PROPERTY_SENTINEL = "<New property...>"

    def __init__(self, master, sample_class, existing_keys, required_props, ok_text="OK",
                 initial_properties=None):
        super().__init__(master)
        self.title(f"Properties for {sample_class.__name__}")
        self.sample_class = sample_class
        self.result = None
        self.req = required_props
        self.geometry("420x380")
        self.resizable(False, True)

        self.prop_frame = ttk.Frame(self)
        self.prop_frame.pack(fill="both", expand=True, padx=8, pady=8)

        self.rows = []  # (key_var, val_var, key_cb)
        ttk.Label(self.prop_frame, text="Required properties:").grid(row=0, column=0, columnspan=3, sticky="w")

        self.existing_keys = sorted({
            str(k).strip()
            for k in existing_keys
            if str(k).strip() and str(k).strip() != self.NEW_PROPERTY_SENTINEL
        })
        r = 1
        for rp in self.req:
            kv = tk.StringVar(value=rp)
            vv = tk.StringVar()
            cb = ttk.Combobox(self.prop_frame, values=[rp], textvariable=kv, state="readonly", width=22)
            cb.grid(row=r, column=0, padx=2, pady=2, sticky="w")
            ent = ttk.Entry(self.prop_frame, textvariable=vv, width=28)
            ent.grid(row=r, column=1, padx=2, pady=2, sticky="w")
            self.rows.append((kv, vv, cb))
            r += 1

        ttk.Separator(self.prop_frame).grid(row=r, column=0, columnspan=3, sticky="ew", pady=6)
        r += 1
        ttk.Label(self.prop_frame, text="Optional properties:").grid(row=r, column=0, columnspan=3, sticky="w")
        r += 1

        self.opt_container = ttk.Frame(self.prop_frame)
        self.opt_container.grid(row=r, column=0, columnspan=3, sticky="ew")
        r += 1

        self.btn_add = ttk.Button(self.prop_frame, text="Add property row", command=self.add_optional_row)
        self.btn_add.grid(row=r, column=0, sticky="w", pady=6)

        btn_frame = ttk.Frame(self)
        btn_frame.pack(pady=4)
        self.ok_btn = ttk.Button(btn_frame, text=ok_text, command=self.on_ok, default="active")
        self.ok_btn.pack(side="left", padx=5)
        self.cancel_btn = ttk.Button(btn_frame, text="Cancel", command=self.on_cancel)
        self.cancel_btn.pack(side="left", padx=5)

        self.add_optional_row()
        initial_properties = dict(initial_properties or {})
        required_rows = {key.get(): value for key, value, _widget in self.rows}
        for key, value in initial_properties.items():
            if key in required_rows:
                required_rows[key].set(str(value))
                continue
            blank = next(((key_var, value_var) for key_var, value_var, _widget in self.rows
                          if not key_var.get()), None)
            if blank is None:
                blank = self.add_optional_row()
            blank[0].set(str(key))
            blank[1].set(str(value))

        self.transient(master)
        try:
            self.grab_set()
        except Exception:
            pass
        self.lift()
        self.focus_force()

        self.bind("<Return>", self._handle_enter)
        self.bind("<KP_Enter>", self._handle_enter)
        self.bind("<Escape>", lambda event: self.on_cancel())
        self.protocol("WM_DELETE_WINDOW", self.on_cancel)

    def _handle_enter(self, event=None):
        if event and event.widget == getattr(self, "cancel_btn", None):
            self.on_cancel()
            return "break"
        if event and hasattr(self, "btn_add") and event.widget == self.btn_add:
            self.add_optional_row()
            return "break"
        self.on_ok()
        return "break"

    def optional_key_values(self):
        return [self.BLANK_PROPERTY_KEY] + self.existing_keys + [self.NEW_PROPERTY_SENTINEL]

    def refresh_optional_comboboxes(self):
        values = self.optional_key_values()
        for child in self.opt_container.winfo_children():
            if isinstance(child, ttk.Combobox):
                child["values"] = values

    def add_optional_row(self):
        # Determine next available row index inside the optional container by inspecting existing widgets' rows
        existing_rows = [int(w.grid_info().get('row', 0)) for w in self.opt_container.grid_slaves()]
        row_index = max(existing_rows) + 1 if existing_rows else 0

        kv = tk.StringVar()
        vv = tk.StringVar()
        cb = ttk.Combobox(self.opt_container, values=self.optional_key_values(), textvariable=kv, width=22)
        cb.grid(row=row_index, column=0, padx=2, pady=2, sticky="w")
        ent = ttk.Entry(self.opt_container, textvariable=vv, width=28)
        ent.grid(row=row_index, column=1, padx=2, pady=2, sticky="w")

        def on_select(_event):
            if kv.get() == self.NEW_PROPERTY_SENTINEL:
                new_key = simpledialog.askstring("New property", "Enter new property name:", parent=self)
                new_key = "" if new_key is None else new_key.strip()
                if not new_key:
                    kv.set(self.BLANK_PROPERTY_KEY)
                    return
                if new_key == self.NEW_PROPERTY_SENTINEL:
                    messagebox.showerror("Invalid property", f"{self.NEW_PROPERTY_SENTINEL} is reserved for the new-property menu item.", parent=self)
                    kv.set(self.BLANK_PROPERTY_KEY)
                    return
                if new_key not in self.existing_keys:
                    self.existing_keys.append(new_key)
                    self.existing_keys.sort()
                kv.set(new_key)
                self.refresh_optional_comboboxes()

        cb.bind("<<ComboboxSelected>>", on_select)
        self.rows.append((kv, vv, cb))
        return kv, vv

    def on_ok(self):
        props = {}
        # Collect required
        for kv, vv, _ in self.rows:
            k = kv.get().strip()
            v = vv.get()
            if not k or k == self.NEW_PROPERTY_SENTINEL:
                continue
            if k in props:
                messagebox.showerror("Error", f"Duplicate property key: {k}", parent=self)
                return
            props[k] = v
        # Validate required
        missing = [r for r in self.req if r not in props or props[r] == ""]
        if missing:
            messagebox.showerror("Missing", f"Missing required properties: {', '.join(missing)}", parent=self)
            return
        self.result = props
        self.destroy()

    def on_cancel(self):
        self.result = None
        self.destroy()

# ---------- Main GUI ----------


class AddClassDialog(tk.Toplevel):
    def __init__(self, master, browser):
        super().__init__(master)
        self.title("Add New Structure")
        self.geometry("400x400")
        self.grab_set()
        self.browser = browser

        ttk.Label(self, text="Warning: Samples and processing steps cannot be deleted.\nBe careful not to clutter your database structure.", foreground="red", justify="center").pack(pady=10)

        form = ttk.Frame(self)
        form.pack(fill="both", expand=True, padx=10, pady=5)

        ttk.Label(form, text="Class Name:").grid(row=0, column=0, sticky="w", pady=5)
        self.name_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.name_var).grid(row=0, column=1, sticky="ew", pady=5)

        ttk.Label(form, text="Base Class:").grid(row=1, column=0, sticky="w", pady=5)
        self.base_var = tk.StringVar(value="Sample")
        ttk.Combobox(form, textvariable=self.base_var, values=["Sample", "Processing_Step"], state="readonly").grid(row=1, column=1, sticky="ew", pady=5)

        ttk.Label(form, text="Required Properties (comma-separated):").grid(row=2, column=0, columnspan=2, sticky="w", pady=(10,0))
        self.req_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.req_var).grid(row=3, column=0, columnspan=2, sticky="ew", pady=5)

        lists_frame = ttk.Frame(form)
        lists_frame.grid(row=4, column=0, columnspan=2, sticky="nsew", pady=10)
        lists_frame.columnconfigure(0, weight=1)
        lists_frame.columnconfigure(1, weight=1)

        ttk.Label(lists_frame, text="Permitted Children:").grid(row=0, column=0, sticky="w")
        self.children_list = tk.Listbox(lists_frame, selectmode="multiple", height=6, exportselection=False)
        self.children_list.grid(row=1, column=0, sticky="nsew", padx=(0, 5))

        ttk.Label(lists_frame, text="Permitted Parents:").grid(row=0, column=1, sticky="w")
        self.parents_list = tk.Listbox(lists_frame, selectmode="multiple", height=6, exportselection=False)
        self.parents_list.grid(row=1, column=1, sticky="nsew", padx=(5, 0))

        # Populate children list
        import json
        self.schema = load_database_structure()
        classes = sorted([c for c in schema_class_names(self.schema) if c not in ['Sample', 'Processing_Step']])
        for c in classes:
            self.children_list.insert(tk.END, c)
            self.parents_list.insert(tk.END, c)

        form.columnconfigure(1, weight=1)
        form.rowconfigure(4, weight=1)

        ttk.Button(self, text="Create", command=self.create_class).pack(pady=10)

    def create_class(self):
        name = self.name_var.get().strip()
        base = self.base_var.get().strip()
        reqs = [r.strip() for r in self.req_var.get().split(',') if r.strip()]
        
        sel_children = self.children_list.curselection()
        perm_children = [self.children_list.get(i) for i in sel_children]
        
        sel_parents = self.parents_list.curselection()
        perm_parents = [self.parents_list.get(i) for i in sel_parents]

        if not name:
            messagebox.showwarning("Input Error", "Class name cannot be empty.")
            return
        if not name.isidentifier():
            messagebox.showwarning("Input Error", "Class name must be a valid identifier (no spaces).")
            return
        if name.startswith("__"):
            messagebox.showwarning("Input Error", "Class names beginning with '__' are reserved.")
            return
        if name in self.schema:
            messagebox.showwarning("Input Error", "Class already exists.")
            return

        def apply(schema):
            if name in schema:
                raise ValueError(f"Class {name} already exists.")
            schema[name] = {
                "base": base,
                "required": reqs,
                "custom": [],
                "permitted_children": perm_children,
            }
            for parent in perm_parents:
                if parent not in schema:
                    raise ValueError(f"Parent class {parent} no longer exists.")
                if name not in schema[parent].get("permitted_children", []):
                    schema[parent].setdefault("permitted_children", []).append(name)

        try:
            update_database_structure(apply)
            self.schema = load_database_structure()
        except Exception as exc:
            messagebox.showerror("Error", f"Failed to create class: {exc}", parent=self)
            return

        import database_classes
        if hasattr(database_classes, "create_class_from_schema"):
            database_classes.create_class_from_schema(name)
            
        if self.browser: self.browser.populate_hierarchy()
        self.destroy()
        messagebox.showinfo("Success", f"Class {name} created successfully.")


class StructureBrowser(tk.Toplevel):
    def __init__(self, master):
        super().__init__(master)
        self.title("Structure Browser")
        self.geometry("900x600")
        self.grab_set()

        main_paned = ttk.PanedWindow(self, orient="horizontal")
        main_paned.pack(fill="both", expand=True, padx=10, pady=10)

        # Left pane: Class hierarchy
        left_frame = ttk.Frame(main_paned)
        main_paned.add(left_frame, weight=1)

        ttk.Label(left_frame, text="Class Hierarchy", font=("TkDefaultFont", 10, "bold")).pack(anchor="w", pady=(0, 5))
        
        self.tree = ttk.Treeview(left_frame, show="tree")
        self.tree.pack(fill="both", expand=True)
        sb1 = ttk.Scrollbar(left_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb1.set)
        sb1.pack(side="right", fill="y")
        
        self.tree.bind("<<TreeviewSelect>>", self.on_class_select)

        # Right pane: Properties
        right_frame = ttk.Frame(main_paned)
        main_paned.add(right_frame, weight=2)
        
        ttk.Label(right_frame, text="Permitted Children", font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
        self.perm_list = tk.Listbox(right_frame, height=5)
        self.perm_list.pack(fill="x", pady=(0, 10))

        ttk.Label(right_frame, text="Required Properties", font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
        self.req_list = tk.Listbox(right_frame, height=5)
        self.req_list.pack(fill="x", pady=(0, 10))

        ttk.Label(right_frame, text="Custom Properties", font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
        self.cust_list = tk.Listbox(right_frame, height=8)
        self.cust_list.pack(fill="both", expand=True, pady=(0, 5))

        add_frame = ttk.Frame(right_frame)
        add_frame.pack(fill="x", pady=5)
        
        self.new_prop_var = tk.StringVar()
        self.prop_entry = ttk.Entry(add_frame, textvariable=self.new_prop_var)
        self.prop_entry.pack(side="left", fill="x", expand=True, padx=(0, 5))
        
        ttk.Button(add_frame, text="Add Property", command=self.add_custom_property).pack(side="left")
        

        self.populate_hierarchy()
        
    def populate_hierarchy(self):
        for i in self.tree.get_children():
            self.tree.delete(i)
            
        import json
        try:
            schema = load_database_structure()
        except:
            schema = {}
            
        samp_iid = self.tree.insert("", "end", text="Samples", iid="Samples")
        proc_iid = self.tree.insert("", "end", text="Processing Steps", iid="Processing Steps")
        self.tree.item(samp_iid, open=True)
        self.tree.item(proc_iid, open=True)
        
        for name, config in schema_class_items(schema):
            if name in ['Sample', 'Processing_Step']: continue
            base = config.get("base")
            if base == "Processing_Step":
                self.tree.insert(proc_iid, "end", text=name, iid=name)
            else:
                self.tree.insert(samp_iid, "end", text=name, iid=name)

    def on_class_select(self, event):
        sel = self.tree.selection()
        if not sel: return
        cls_name = sel[0]
        if cls_name in ["Samples", "Processing Steps"]: return
        
        self.req_list.delete(0, tk.END)
        self.cust_list.delete(0, tk.END)
        self.perm_list.delete(0, tk.END)
        
        import json
        schema = load_database_structure()
            
        config = schema.get(cls_name, {})
        for r in config.get("required", []): self.req_list.insert(tk.END, r)
        for c in config.get("custom", []): self.cust_list.insert(tk.END, c)
        for p in config.get("permitted_children", []): self.perm_list.insert(tk.END, p)
            
    def add_custom_property(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showwarning("Select", "Select a class first.")
            return
            
        cls_name = sel[0]
        if cls_name in ["Samples", "Processing Steps"]: return
        
        new_prop = self.new_prop_var.get().strip()
        if not new_prop: return
        
        import json
        try:
            added = False
            def apply(schema):
                nonlocal added
                if cls_name not in schema:
                    raise ValueError(f"Class {cls_name} no longer exists.")
                if new_prop not in schema[cls_name]["custom"] and new_prop not in schema[cls_name]["required"]:
                    schema[cls_name]["custom"].append(new_prop)
                    added = True
            update_database_structure(apply)

            if added:
                self.cust_list.insert(tk.END, new_prop)
                self.new_prop_var.set("")
            else:
                messagebox.showinfo("Exists", "Property already exists.")
        except Exception as e:
            messagebox.showerror("Error", f"Failed to add property: {e}")

    def open_advanced(self):
        AddClassDialog(self, self)

class SampleTreeGUI:
    def __init__(self, root, initial_project=None, initial_hexcode=None,
                 new_child_proposal=None):
        self.root = root
        self.root.title(f"Sample Tree Manager - {TREE_STORAGE_DIR}")
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)
        self.initial_target_hexcode = initial_hexcode
        self.initial_child_proposal = new_child_proposal
        self.discover_btn = None
        self.multi_trees = {}
        self.treeview_index = {}
        self.treeview_system_iids = {}
        self.sort_mode = "none"
        self.sort_state = {}
        self.properties_panel = None
        self.properties_panel_tree = None
        self.unsaved_changes = set()
        self.clipboard_node = None
        
        # Global Keyboard Shortcuts
        self.root.bind("<Control-f>", lambda e: self.search_property())
        self.root.bind("<Control-F>", lambda e: self.search_property())
        self.root.bind("<Control-s>", self._save_tree_shortcut)
        self.root.bind("<Control-Shift-S>", self._save_archive_and_close_shortcut)
        self.root.bind("<Control-Shift-C>", self.copy_selected_node_id)
        
        # Threading state variables
        self._loading_thread = None
        self._thread_result = None
        self._thread_error = None
        
        # Menu Bar
        menubar = tk.Menu(self.root)
        self.root.config(menu=menubar)
        
        # File Menu
        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="New Tree", command=self.create_new_tree)
        file_menu.add_command(label="Load Tree", command=self.load_tree)
        file_menu.add_command(label="Load Multiple Trees", command=self.load_multiple_trees)
        file_menu.add_separator()
        file_menu.add_command(label="Save Tree", command=self.save_tree, accelerator="Ctrl+S")
        file_menu.add_command(
            label="Save, Archive and Close",
            command=self._save_archive_and_close,
            accelerator="Ctrl+Shift+S",
        )
        file_menu.add_command(label="Close Selected Trees", command=self.close_selected_trees)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.on_closing)
        menubar.add_cascade(label="File", menu=file_menu)
        
        # View Menu
        view_menu = tk.Menu(menubar, tearoff=0)
        view_menu.add_command(label="Toggle Rainbow Mode", command=self.toggle_rainbow_mode)
        menubar.add_cascade(label="View", menu=view_menu)
        
        # Tools Menu
        tools_menu = tk.Menu(menubar, tearoff=0)
        tools_menu.add_command(label="Search", command=self.search_property)
        tools_menu.add_command(label="Structure Browser", command=self.open_structure_browser)
        menubar.add_cascade(label="Tools", menu=tools_menu)

        # Advanced Menu
        advanced_menu = tk.Menu(menubar, tearoff=0)
        advanced_menu.add_command(label="Add New Structure", command=lambda: AddClassDialog(self.root, None))
        advanced_menu.add_command(label="Import Legacy Keys", command=self.import_legacy_keys)
        advanced_menu.add_separator()
        advanced_menu.add_command(label="Identifier Settings", command=self.open_identifier_settings)
        
        # Settings Menu
        settings_menu = tk.Menu(menubar, tearoff=0)
        self.auto_load_startup = tk.BooleanVar(value=True)
        self.auto_expand_startup = tk.BooleanVar(value=True)
        settings_menu.add_checkbutton(label="Auto-Load Databases on Startup", variable=self.auto_load_startup, command=self.toggle_auto_load)
        settings_menu.add_checkbutton(label="Auto-Expand Databases on Load", variable=self.auto_expand_startup, command=self.toggle_auto_expand)
        settings_menu.add_separator()
        settings_menu.add_command(label="Backup Settings", command=self.open_backup_settings)
        menubar.add_cascade(label="Settings", menu=settings_menu)
        
        menubar.add_cascade(label="Advanced", menu=advanced_menu)
        
        # Help Menu
        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="Help Documentation", command=self.open_help)
        menubar.add_cascade(label="Help", menu=help_menu)
        
        # Check for restored schema
        import database_classes
        if getattr(database_classes, "RESTORED_DEFAULT_SCHEMA", False):
            def show_warn():
                messagebox.showwarning("Default Structure Restored", "database_structure.json was missing.\n\nA default structure has been recreated.", parent=self.root)
            self.root.after(1000, show_warn)

        main = ttk.Frame(root)
        main.pack(fill="both", expand=True, padx=6, pady=6)



        # 3. Main Split View
        paned_main = ttk.PanedWindow(main, orient="horizontal")
        paned_main.pack(fill="both", expand=True, pady=6)

        treeview_frame = ttk.Frame(paned_main)
        self.treeview = ttk.Treeview(treeview_frame)
        self.treeview.pack(side="left", fill="both", expand=True)
        treeview_scrollbar = ttk.Scrollbar(treeview_frame, orient="vertical", command=self.treeview.yview)
        treeview_scrollbar.pack(side="right", fill="y")
        self.treeview.configure(yscrollcommand=treeview_scrollbar.set)
        paned_main.add(treeview_frame, weight=3)

        self.properties_panel = ttk.Frame(paned_main)
        ttk.Label(self.properties_panel, text="Properties", font=("TkDefaultFont", 10, "bold")).pack(anchor="w", padx=4, pady=4)
        properties_frame = ttk.LabelFrame(self.properties_panel, text="Node Properties")
        properties_frame.pack(fill="both", expand=True, padx=4, pady=2)
        self.properties_panel_tree = ttk.Treeview(
            properties_frame,
            columns=("property", "value"),
            show="tree",
            displaycolumns=("property", "value"),
        )
        self.properties_panel_tree.column("#0", width=0, stretch=False)
        self.properties_panel_tree.column("property", width=110, anchor="w")
        self.properties_panel_tree.column("value", width=180, anchor="w")
        try:
            self.properties_panel_tree.tag_configure("section_header", font=("TkDefaultFont", 9, "bold"))
            self.properties_panel_tree.tag_configure("filepath", foreground="#0066cc", font=("TkDefaultFont", 9, "underline"))
        except Exception:
            pass
        properties_sb = ttk.Scrollbar(properties_frame, orient="vertical", command=self.properties_panel_tree.yview)
        self.properties_panel_tree.configure(yscrollcommand=properties_sb.set)
        properties_sb.pack(side="right", fill="y")
        self.properties_panel_tree.pack(fill="both", expand=True)
        self.properties_panel_tree.bind("<Double-1>", self.on_property_double_click)
        self.properties_panel_tree.bind("<Button-3>", self.on_properties_right_click)
        self.properties_panel_tree.bind("<Button-2>", self.on_properties_right_click)
        self.properties_panel_tree.bind("<Control-c>", self.copy_property_to_clipboard)
        self.properties_panel_tree.bind("<Control-v>", self.paste_property_from_clipboard)
        self.properties_panel_tree.bind("<Control-V>", self.paste_property_from_clipboard)
        
        paned_main.add(self.properties_panel, weight=2)

        self.treeview.bind("<<TreeviewSelect>>", self.on_select)
        self.treeview.bind("<Control-c>", self.copy_to_clipboard)
        self.treeview.bind("<Control-v>", self.paste_from_clipboard)

        # 1. Quick Access Top Bar
        top_bar = ttk.Frame(main)
        top_bar.pack(fill="x", pady=(0, 2))
        ttk.Button(top_bar, text="Load Tree", command=self.load_tree).pack(side="left", padx=2)
        ttk.Button(top_bar, text="Close Selected Trees", command=self.close_selected_trees).pack(side="left", padx=2)
        ttk.Button(top_bar, text="Collapse All", command=self.collapse_all_trees).pack(side="left", padx=2)
        ttk.Button(top_bar, text="Expand All", command=self.expand_all_trees).pack(side="left", padx=2)
        ttk.Button(top_bar, text="Search", command=self.search_property).pack(side="left", padx=2)
        self.save_btn = ttk.Button(top_bar, text="Save Tree", command=self.save_tree)
        self.save_btn.pack(side="left", padx=2)
        self.save_archive_btn = ttk.Button(top_bar, text="Save, Archive and Close", command=self._save_archive_and_close)
        self.save_archive_btn.pack(side="left", padx=2)
        
        # Hidden Rainbow Button for backward compatibility if needed by mode changes
        self.rainbow_active = False

        # 2. Sorting Frame
        sort_frame = ttk.Frame(main)
        sort_frame.pack(fill="x", pady=(0, 6))
        ttk.Label(sort_frame, text="Sort by:").pack(side="left", padx=2)
        self.sort_var = tk.StringVar(value="none")
        ttk.Radiobutton(sort_frame, text="None", variable=self.sort_var, value="none", command=self.on_sort_changed).pack(side="left")
        ttk.Radiobutton(sort_frame, text="Name", variable=self.sort_var, value="name", command=self.on_sort_changed).pack(side="left")
        ttk.Radiobutton(sort_frame, text="Date Created", variable=self.sort_var, value="date_created", command=self.on_sort_changed).pack(side="left")

        # 4. Action Frame (Selected Node Actions)
        action_frame = ttk.LabelFrame(main, text="Selected Node Actions")
        action_frame.pack(fill="x", pady=4)

        # Row 0: Selected Node info
        ttk.Label(action_frame, text="Selected Node:").grid(row=0, column=0, sticky="w", padx=4, pady=4)
        self.parent_label_var = tk.StringVar(value="-")
        ttk.Label(action_frame, textvariable=self.parent_label_var).grid(row=0, column=1, sticky="w", padx=4, pady=4)

        # Row 1: Node Actions (Edit, Copy, Delete)
        node_actions_frame = ttk.Frame(action_frame)
        node_actions_frame.grid(row=1, column=0, columnspan=2, sticky="w", padx=4, pady=2)
        self.edit_btn = ttk.Button(node_actions_frame, text="Edit Node", command=self.edit_node)
        self.edit_btn.pack(side="left", padx=(0, 4))
        self.copy_btn = ttk.Button(node_actions_frame, text="Copy Node", command=self.copy_to_clipboard)
        self.copy_btn.pack(side="left", padx=4)
        self.delete_btn = ttk.Button(node_actions_frame, text="Delete Node", command=self.delete_node)
        self.delete_btn.pack(side="left", padx=4)

        # Row 2: Add Child section
        child_frame = ttk.Frame(action_frame)
        child_frame.grid(row=2, column=0, columnspan=2, sticky="w", padx=4, pady=2)
        ttk.Label(child_frame, text="Child Class:").pack(side="left", padx=(0, 4))
        self.class_var = tk.StringVar()
        self.class_cb = ttk.Combobox(child_frame, textvariable=self.class_var, width=28, state="readonly")
        self.class_cb.pack(side="left", padx=4)
        self.create_child_btn = ttk.Button(child_frame, text="Create Child Node", command=self.add_child_node)
        self.create_child_btn.pack(side="left", padx=4)
        

        # 5. Status Bar
        status_frame = ttk.Frame(main)
        status_frame.pack(fill="x", side="bottom")

        self.status_var = tk.StringVar()
        ttk.Label(status_frame, textvariable=self.status_var, relief="sunken", anchor="w").pack(side="left", fill="x", expand=True)
        ttk.Label(status_frame, text=f"Workspace: {TREE_STORAGE_DIR}", relief="sunken", anchor="e").pack(side="right")

        self.refresh_status("Ready")
        self._update_edit_controls(None)

        try:
            cache = self.load_cache()
            self.auto_load_startup.set(cache.get("auto_load_startup", True))
            self.auto_expand_startup.set(cache.get("auto_expand_startup", True))

            trees_to_load = []

            if initial_project:
                proj_path = resolve_project_file(initial_project)
                if proj_path:
                    trees_to_load = [proj_path]
                else:
                    messagebox.showwarning("Project Not Found", f"Project '{initial_project}' could not be found.")

            if not trees_to_load and initial_hexcode and not initial_project:
                # If only hexcode was provided, see if it is in valid_trees from cache
                # or if we can locate which project file contains it
                cached_trees = cache.get("last_trees", [])
                if not cached_trees and cache.get("last_tree"):
                    cached_trees = [cache.get("last_tree")]
                valid_cached = [t for t in cached_trees if os.path.exists(t)]

                hex_proj = find_project_file_by_hexcode(initial_hexcode)
                if hex_proj:
                    if self.auto_load_startup.get() and valid_cached:
                        if hex_proj not in valid_cached:
                            trees_to_load = valid_cached + [hex_proj]
                        else:
                            trees_to_load = valid_cached
                    else:
                        trees_to_load = [hex_proj]
                elif self.auto_load_startup.get() and valid_cached:
                    trees_to_load = valid_cached

            if not trees_to_load and not initial_project:
                if self.auto_load_startup.get():
                    last_trees = cache.get("last_trees", [])
                    if not last_trees and cache.get("last_tree"):
                        last_trees = [cache.get("last_tree")]
                    valid_trees = [t for t in last_trees if os.path.exists(t)]
                    if valid_trees:
                        trees_to_load = valid_trees

            if trees_to_load:
                self._load_multiple_specific_trees(trees_to_load)
            elif self.initial_target_hexcode:
                target_hex = self.initial_target_hexcode
                self.initial_target_hexcode = None
                self.root.after_idle(lambda: self._select_and_highlight(target_hex))
        except Exception:
            pass

    def toggle_auto_load(self):
        self.save_cache({"auto_load_startup": self.auto_load_startup.get()})

    def toggle_auto_expand(self):
        self.save_cache({"auto_expand_startup": self.auto_expand_startup.get()})

    def update_last_trees_cache(self):
        paths = [info["file"] for info in self.multi_trees.values()]
        self.save_cache({"last_trees": paths})

    @staticmethod
    def _load_tree_with_stable_fingerprint(path, attempts=3):
        """Load a file only when its contents remain stable for the full read."""
        for _attempt in range(attempts):
            before = file_fingerprint(path)
            tree = deserialize_tree(path)
            after = file_fingerprint(path)
            if before == after:
                return tree, after
        raise RuntimeError("The database changed repeatedly while it was being loaded.")

    def _thread_load_worker(self, filenames):
        loaded = {}
        try:
            failed = []
            for idx, path in enumerate(filenames):
                database_lock = DatabaseFileLock(path)
                try:
                    editable = database_lock.acquire()
                    tree, fingerprint = self._load_tree_with_stable_fingerprint(path)
                    system_node = tree.get_node(tree.root)
                    system_name = system_node.data.get("Sample_System", "") if system_node else ""
                    sort_mode = system_node.data.get("sort_mode", "none") if system_node else "none"
                    key = f"{idx:04d}_{os.path.basename(path)}"
                    loaded[key] = {
                        "tree": tree,
                        "file": path,
                        "label": f"{system_name}" if system_name else os.path.basename(path),
                        "sort_mode": sort_mode,
                        "database_lock": database_lock if editable else None,
                        "read_only": not editable,
                        "read_only_reason": database_lock.reason if not editable else "",
                        "lock_owner": database_lock.owner_metadata,
                        "fingerprint": fingerprint,
                    }
                except Exception as e:
                    database_lock.release()
                    failed.append(f"{os.path.basename(path)}: {e}")
            self._thread_result = {"loaded": loaded, "failed": failed}
        except Exception as e:
            for info in loaded.values():
                lock = info.get("database_lock")
                if lock:
                    lock.release()
            self._thread_error = e

    def _poll_loading_status(self, dot_count, filenames):
        if self._loading_thread and self._loading_thread.is_alive():
            dots = "." * (dot_count + 1)
            msg = f"Loading trees{dots}"
            self.refresh_status(msg)
            self.root.after(250, self._poll_loading_status, (dot_count + 1) % 4, filenames)
        else:
            if self._thread_error:
                messagebox.showerror("Error", f"Failed to load: {self._thread_error}")
                self.refresh_status("Ready")
            else:
                try:
                    loaded = self._thread_result["loaded"]
                    failed = self._thread_result["failed"]
                    if not loaded and not failed:
                        self.refresh_status("Ready")
                        return

                    start_idx = len(self.multi_trees)
                    appended_count = 0
                    read_only_loaded = []
                    for i, (k, v) in enumerate(loaded.items()):
                        norm_v = os.path.normcase(os.path.normpath(v["file"]))
                        existing = any(os.path.normcase(os.path.normpath(info["file"])) == norm_v for info in self.multi_trees.values())
                        if not existing:
                            new_key = f"{start_idx + i:04d}_{os.path.basename(v['file'])}"
                            self.multi_trees[new_key] = {key: val for key, val in v.items() if key != "sort_mode"}
                            self.sort_state[new_key] = v["sort_mode"]
                            appended_count += 1
                            if v.get("read_only"):
                                read_only_loaded.append(self.multi_trees[new_key])
                        else:
                            lock = v.get("database_lock")
                            if lock:
                                lock.release()
                    
                    self.sort_var.set("none")
                    self.populate_treeview()
                    if hasattr(self, 'auto_expand_startup') and self.auto_expand_startup.get():
                        self.expand_all_trees()
                    self.parent_label_var.set("-")
                    self.class_cb['values'] = []
                    self.class_var.set("")
                    self._hide_discover_button()
                    self.update_last_trees_cache()
                    
                    total_open = len(self.multi_trees)
                    msg = f"Loaded {appended_count} trees. Workspace has {total_open} total."
                    if appended_count < len(loaded):
                        msg += f" ({len(loaded) - appended_count} already open)"
                    self.refresh_status(msg)
                    
                    if failed:
                        messagebox.showwarning("Load Errors", "\n".join(failed))
                    if read_only_loaded:
                        self._show_read_only_warning(read_only_loaded)

                    if getattr(self, "initial_target_hexcode", None):
                        target_hex = self.initial_target_hexcode
                        self.initial_target_hexcode = None
                        self.root.after_idle(lambda: self._select_and_highlight(target_hex))
                except Exception as e:
                    active_locks = {
                        id(info.get("database_lock"))
                        for info in self.multi_trees.values()
                        if info.get("database_lock")
                    }
                    for info in loaded.values():
                        lock = info.get("database_lock")
                        if lock and id(lock) not in active_locks:
                            lock.release()
                    messagebox.showerror("Error", f"Failed to finalize load: {e}")
                    self.refresh_status("Ready")

    def _select_and_highlight(self, hexcode_or_id):
        found = self.select_node_by_id(hexcode_or_id)
        if not found:
            self.refresh_status(f"Sample hex code '{hexcode_or_id}' not found.")
            messagebox.showwarning("Sample Not Found", f"Sample hex code '{hexcode_or_id}' was not found in the loaded database(s).")
        elif self.initial_child_proposal:
            proposal = self.initial_child_proposal
            self.initial_child_proposal = None
            self.root.after_idle(lambda: self.open_new_child_proposal(proposal))

    def _safe_after(self, delay, func):
        def wrapper():
            try:
                if hasattr(self, "root") and self.root.winfo_exists():
                    func()
            except Exception:
                pass
        try:
            if hasattr(self, "root") and self.root.winfo_exists():
                return self.root.after(delay, wrapper)
        except Exception:
            pass
        return None

    def _safe_see(self, iid):
        try:
            if hasattr(self, "treeview") and self.treeview.winfo_exists():
                self.treeview.see(iid)
        except Exception:
            pass

    def find_node_by_id(self, hexcode_or_id):
        """
        Finds a tree node and its system key matching the given hexcode or ID.
        Checks exact match first, then case-insensitive.
        """
        if not hexcode_or_id:
            return None, None
        clean_hex = str(hexcode_or_id).strip()
        for sk, s_info in self.multi_trees.items():
            tree = s_info.get("tree")
            if not tree:
                continue
            node = tree.get_node(clean_hex)
            if node is not None:
                return node, sk
        for sk, s_info in self.multi_trees.items():
            tree = s_info.get("tree")
            if not tree:
                continue
            for node in tree.all_nodes():
                if str(node.identifier).strip().lower() == clean_hex.lower():
                    return node, sk
        return None, None

    def select_node_by_id(self, hexcode_or_id, system_key=None):
        """
        Finds a node by its hexcode / ID, expands its parent path,
        scrolls to it, and selects it as if the user clicked on it.
        """
        if not hexcode_or_id:
            return False

        target_node = None
        target_system_key = system_key

        if target_system_key and target_system_key in self.multi_trees:
            tree = self.multi_trees[target_system_key]["tree"]
            node = tree.get_node(str(hexcode_or_id).strip())
            if node is None:
                for n in tree.all_nodes():
                    if str(n.identifier).strip().lower() == str(hexcode_or_id).strip().lower():
                        node = n
                        break
            if node is not None:
                target_node = node

        if not target_node:
            target_node, target_system_key = self.find_node_by_id(hexcode_or_id)

        if not target_node or not target_system_key:
            return False

        tree = self.multi_trees[target_system_key]["tree"]
        node_id = target_node.identifier

        # Build path from target to root
        path = []
        cur = node_id
        while True:
            node = tree.get_node(cur)
            if node is None:
                break
            path.append(cur)
            parent = tree.parent(cur)
            if parent is None:
                break
            cur = parent.identifier

        # Expand all ancestor nodes
        for nid in reversed(path):
            iid = self._get_treeview_iid(target_system_key, nid)
            if not iid:
                continue
            try:
                self.treeview.item(iid, open=True)
            except Exception:
                pass

        target_iid = self._get_treeview_iid(target_system_key, node_id)
        if target_iid:
            try:
                self.root.update_idletasks()
                self.treeview.selection_set(target_iid)
                self.treeview.focus(target_iid)
                self.treeview.focus_set()
                self.treeview.see(target_iid)
                self.on_select(None)
                # Re-apply see after brief delay in case layout shifts
                self._safe_after(100, lambda: self._safe_see(target_iid))
                return True
            except Exception:
                pass
        return False

    def load_tree_by_name(self, project_name, target_hexcode=None):
        """
        Loads a database project by name or path and optionally focuses a target hexcode node.
        """
        path = resolve_project_file(project_name)
        if not path:
            messagebox.showwarning("Project Not Found", f"Database project '{project_name}' could not be found.")
            return False

        if target_hexcode:
            self.initial_target_hexcode = target_hexcode

        # Check if already loaded
        norm_path = os.path.normcase(os.path.normpath(path))
        already_loaded_key = None
        for sk, info in self.multi_trees.items():
            if os.path.normcase(os.path.normpath(info.get("file", ""))) == norm_path:
                already_loaded_key = sk
                break

        if already_loaded_key:
            if target_hexcode:
                self.initial_target_hexcode = None
                self.select_node_by_id(target_hexcode, system_key=already_loaded_key)
            return True

        if self._loading_thread and self._loading_thread.is_alive():
            # Already loading; the target_hexcode is queued and will be selected upon completion
            return True

        self._load_multiple_specific_trees([path])
        return True

    def _load_multiple_specific_trees(self, filenames):
        if self._loading_thread and self._loading_thread.is_alive():
            messagebox.showinfo("Wait", "A database is currently loading.")
            return
            
        self._thread_result = None
        self._thread_error = None
        self._loading_thread = threading.Thread(target=self._thread_load_worker, args=([filenames]), daemon=True)
        self._loading_thread.start()
        self._poll_loading_status(0, filenames)

    def get_cache_file(self):
        return os.path.join(BASE_DIR, ".db_cache.json")

    def load_cache(self):
        cache_file = self.get_cache_file()
        if os.path.exists(cache_file):
            try:
                with open(cache_file, "r") as f:
                    import json
                    return json.load(f)
            except Exception:
                pass
        return {}

    def save_cache(self, updates):
        cache_data = self.load_cache()
        cache_data.update(updates)
        cache_file = self.get_cache_file()
        try:
            with open(cache_file, "w") as f:
                import json
                json.dump(cache_data, f)
        except Exception:
            pass

    def open_identifier_settings(self):
        try:
            current_length = get_id_total_length()
        except Exception as exc:
            messagebox.showerror("Identifier Settings", f"Could not read the ID setting:\n{exc}", parent=self.root)
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("Identifier Settings")
        dialog.geometry("520x280")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()

        frame = ttk.Frame(dialog)
        frame.pack(fill="both", expand=True, padx=12, pady=12)
        frame.columnconfigure(1, weight=1)

        length_var = tk.StringVar(value=str(current_length))
        count_var = tk.StringVar(value="1000")
        target_var = tk.StringVar(value="0.01")
        sample_probability_var = tk.StringVar(value="-")
        recommendation_var = tk.StringVar(value="-")

        ttk.Label(frame, text="Current total length:").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Label(frame, text=str(current_length)).grid(row=0, column=1, sticky="w", pady=4)
        ttk.Label(frame, text="Proposed total length:").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Spinbox(
            frame,
            from_=MIN_ID_TOTAL_LENGTH,
            to=MAX_ID_TOTAL_LENGTH,
            textvariable=length_var,
            width=10,
        ).grid(row=1, column=1, sticky="w", pady=4)
        ttk.Label(frame, text="Anticipated nodes:").grid(row=2, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=count_var, width=14).grid(row=2, column=1, sticky="w", pady=4)
        ttk.Label(frame, text="Maximum collision probability (%):").grid(row=3, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=target_var, width=14).grid(row=3, column=1, sticky="w", pady=4)

        ttk.Separator(frame).grid(row=4, column=0, columnspan=2, sticky="ew", pady=8)
        ttk.Label(frame, text="Sample collision probability:").grid(row=5, column=0, sticky="w", pady=3)
        ttk.Label(frame, textvariable=sample_probability_var).grid(row=5, column=1, sticky="w", pady=3)
        ttk.Label(frame, text="Recommended total length:").grid(row=6, column=0, sticky="w", pady=3)
        ttk.Label(frame, textvariable=recommendation_var).grid(row=6, column=1, sticky="w", pady=3)

        def format_probability(value):
            percent = value * 100
            if percent == 0:
                return "0%"
            return f"{percent:.2g}%"

        def recalculate(*_args):
            try:
                length = validate_id_total_length(length_var.get())
                count = int(count_var.get())
                if count < 0:
                    raise ValueError
                target_percent = float(target_var.get())
                if not 0 < target_percent < 100:
                    raise ValueError
                target = target_percent / 100
                sample_probability_var.set(format_probability(collision_probability(count, length, False)))
                recommended = recommend_total_length(count, target)
                recommendation_var.set(str(recommended) if recommended is not None else f">{MAX_ID_TOTAL_LENGTH}")
            except (TypeError, ValueError):
                sample_probability_var.set("-")
                recommendation_var.set("-")

        def save_setting():
            try:
                proposed = validate_id_total_length(length_var.get())
                count = int(count_var.get())
                if count < 0:
                    raise ValueError("Anticipated nodes cannot be negative.")
                target_percent = float(target_var.get())
                if not 0 < target_percent < 100:
                    raise ValueError("Maximum collision probability must be greater than 0% and less than 100%.")
                target = target_percent / 100
                recommended = recommend_total_length(count, target)
                if proposed < current_length:
                    raise ValueError(f"ID length cannot be reduced from {current_length} to {proposed}.")

                if recommended is None:
                    recommendation_note = "The requested probability requires more than 32 characters."
                elif proposed < recommended:
                    recommendation_note = f"The calculated recommendation is {recommended} characters."
                else:
                    recommendation_note = f"The calculated recommendation is {recommended} characters."

                if not messagebox.askyesno(
                    "Confirm ID Length",
                    f"Set the total length for new node IDs to {proposed} characters?\n(existing IDs will remain unchanged)\n\nThis action cannot be undone.",
                    parent=dialog,
                ):
                    return
                if not messagebox.askyesno(
                    "Are You Sure?",
                    "Apply this identifier-length change?",
                    parent=dialog,
                ):
                    return
                set_id_total_length(proposed)
            except Exception as exc:
                messagebox.showerror("Identifier Settings", str(exc), parent=dialog)
                return
            dialog.destroy()

        length_var.trace_add("write", recalculate)
        count_var.trace_add("write", recalculate)
        target_var.trace_add("write", recalculate)
        recalculate()

        buttons = ttk.Frame(frame)
        buttons.grid(row=7, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text="Save", command=save_setting).pack(side="left", padx=4)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="left", padx=4)

    def open_backup_settings(self):
        cache = self.load_cache()
        current_backup = cache.get("secondary_backup_path", "")
        
        dialog = tk.Toplevel(self.root)
        dialog.title("Backup Settings")
        dialog.geometry("500x150")
        dialog.grab_set()
        
        ttk.Label(dialog, text="Secondary Backup Folder (archived copies will also be saved here):").pack(anchor="w", padx=10, pady=(10, 5))
        
        frame = ttk.Frame(dialog)
        frame.pack(fill="x", padx=10, pady=5)
        
        path_var = tk.StringVar(value=current_backup)
        ttk.Entry(frame, textvariable=path_var).pack(side="left", fill="x", expand=True, padx=(0, 5))
        
        def browse():
            folder = filedialog.askdirectory(initialdir=path_var.get() or BASE_DIR, title="Select Secondary Backup Folder")
            if folder:
                path_var.set(folder)
                
        ttk.Button(frame, text="Browse...", command=browse).pack(side="left")
        
        def save():
            new_path = path_var.get().strip()
            self.save_cache({"secondary_backup_path": new_path})
            dialog.destroy()
            messagebox.showinfo("Settings Saved", "Secondary backup location updated.", parent=self.root)
            
        ttk.Button(dialog, text="Save Settings", command=save).pack(pady=10)

    def open_help(self):
        help_file = os.path.join(BASE_DIR, "help.json")
        help_data = {}
        if os.path.exists(help_file):
            try:
                with open(help_file, "r") as f:
                    import json
                    help_data = json.load(f)
            except Exception:
                pass
        
        if not help_data:
            messagebox.showinfo("Help", "Help documentation not found.", parent=self.root)
            return
            
        dialog = tk.Toplevel(self.root)
        dialog.title("Help Documentation")
        dialog.geometry("800x500")
        
        paned = ttk.PanedWindow(dialog, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=10, pady=10)
        
        # Left side: topics
        list_frame = ttk.Frame(paned)
        paned.add(list_frame, weight=1)
        
        topics_list = tk.Listbox(list_frame, font=("TkDefaultFont", 11))
        topics_list.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=topics_list.yview)
        scrollbar.pack(side="right", fill="y")
        topics_list.config(yscrollcommand=scrollbar.set)
        
        # Right side: content
        text_frame = ttk.Frame(paned)
        paned.add(text_frame, weight=3)
        
        content_text = tk.Text(text_frame, wrap="word", font=("TkDefaultFont", 11), state="disabled")
        content_text.pack(side="left", fill="both", expand=True)
        t_scrollbar = ttk.Scrollbar(text_frame, orient="vertical", command=content_text.yview)
        t_scrollbar.pack(side="right", fill="y")
        content_text.config(yscrollcommand=t_scrollbar.set)
        
        topics = list(help_data.keys())
        for topic in topics:
            topics_list.insert(tk.END, topic)
            
        def on_select(evt):
            sel = topics_list.curselection()
            if not sel: return
            idx = sel[0]
            topic = topics_list.get(idx)
            content = help_data.get(topic, "")
            
            content_text.config(state="normal")
            content_text.delete(1.0, tk.END)
            content_text.insert(tk.END, f"{topic}\n", "header")
            content_text.insert(tk.END, f"\n{content}")
            
            content_text.tag_configure("header", font=("TkDefaultFont", 14, "bold"))
            content_text.config(state="disabled")
            
        topics_list.bind("<<ListboxSelect>>", on_select)
        if topics:
            topics_list.selection_set(0)
            on_select(None)
            
    def _archive_to_secondary(self, tree, out_name, sort_mode):
        cache = self.load_cache()
        sec_path = cache.get("secondary_backup_path")
        if sec_path and os.path.isdir(sec_path):
            try:
                out_path = os.path.join(sec_path, out_name)
                serialize_tree(tree, out_path, sort_mode=sort_mode)
            except Exception as e:
                messagebox.showwarning("Backup Failed", f"Failed to archive to secondary location:\n{e}", parent=self.root)

    def open_structure_browser(self):
        StructureBrowser(self.root)

    def refresh_status(self, msg):
        self.status_var.set(msg)

    @staticmethod
    def _owner_description(info):
        owner = info.get("lock_owner") or {}
        username = owner.get("username")
        hostname = owner.get("hostname")
        if username and hostname:
            return f"{username} on {hostname}"
        return username or hostname or "another application instance"

    def _read_only_details(self, info):
        owner = info.get("lock_owner") or {}
        lines = [
            info.get("file", "Unknown database"),
            f"Opened by: {self._owner_description(info)}",
        ]
        if owner.get("opened_at"):
            lines.append(f"Opened at: {owner['opened_at']}")
        if owner.get("pid"):
            lines.append(f"Process ID: {owner['pid']}")
        if info.get("read_only_reason"):
            lines.append(f"Reason: {info['read_only_reason']}")
        return "\n".join(lines)

    def _show_read_only_warning(self, tree_infos):
        dialog = tk.Toplevel(self.root)
        dialog.title("Databases Opened Read-Only")
        dialog.geometry("760x420")
        dialog.minsize(520, 260)
        dialog.transient(self.root)

        frame = ttk.Frame(dialog)
        frame.pack(fill="both", expand=True, padx=10, pady=10)
        ttk.Label(
            frame,
            text="Some databases could not be locked for editing and were loaded read-only.",
            wraplength=720,
        ).pack(anchor="w", pady=(0, 8))

        text_frame = ttk.Frame(frame)
        text_frame.pack(fill="both", expand=True)
        details = "\n\n".join(self._read_only_details(info) for info in tree_infos)
        text = tk.Text(text_frame, wrap="word", height=14)
        text.insert("1.0", details)
        text.configure(state="disabled")
        text.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(text_frame, orient="vertical", command=text.yview)
        scrollbar.pack(side="right", fill="y")
        text.configure(yscrollcommand=scrollbar.set)

        ttk.Button(frame, text="OK", command=dialog.destroy).pack(anchor="e", pady=(8, 0))
        dialog.grab_set()
        dialog.focus_set()

    def _is_tree_writable(self, system_key):
        info = self.multi_trees.get(system_key)
        return bool(info and not info.get("read_only"))

    @staticmethod
    def _generate_node_id(tree, sample_class):
        total_length = get_id_total_length()
        processing_step = issubclass(sample_class, Processing_Step)
        existing_ids = (node.identifier for node in tree.all_nodes_itr())
        return generate_unique_id(existing_ids, total_length, processing_step=processing_step)

    def _ensure_tree_writable(self, system_key, action="modify this database"):
        info = self.multi_trees.get(system_key)
        if info and not info.get("read_only"):
            return True
        if info:
            messagebox.showwarning(
                "Read-Only Database",
                f"Cannot {action}.\n\n{self._read_only_details(info)}\n\n"
                "Close and reopen the database after the editing instance has closed it.",
                parent=self.root,
            )
        return False

    @staticmethod
    def _release_tree_lock(info):
        if not info:
            return
        database_lock = info.get("database_lock")
        if database_lock:
            database_lock.release()
        info["database_lock"] = None

    def _mark_tree_read_only(self, system_key, reason):
        info = self.multi_trees.get(system_key)
        if not info:
            return
        self._release_tree_lock(info)
        info["read_only"] = True
        info["read_only_reason"] = reason
        info["lock_owner"] = {}
        self.populate_treeview()

    def _update_edit_controls(self, ctx):
        writable = bool(ctx and self._is_tree_writable(ctx["system_key"]))
        editable_node = writable and not ctx.get("is_system_root", False) if ctx else False
        self.edit_btn.configure(state="normal" if editable_node else "disabled")
        self.delete_btn.configure(state="normal" if editable_node else "disabled")
        self.create_child_btn.configure(state="normal" if writable else "disabled")
        self.class_cb.configure(state="readonly" if writable else "disabled")

        if self.clipboard_node is None:
            copy_allowed = bool(ctx and not ctx.get("is_system_root", False))
        else:
            copy_allowed = writable
        self.copy_btn.configure(state="normal" if copy_allowed else "disabled")

    def on_sort_changed(self):
        """Called when sort mode changes"""
        states = self._get_open_states()
        for system_key in self.multi_trees.keys():
            self.sort_state[system_key] = self.sort_var.get()
            if self._is_tree_writable(system_key):
                self.unsaved_changes.add(system_key)
        self.populate_treeview(restore_states=states)

    def get_sort_children(self, tree, parent_id, sort_mode="none"):
        """Get children of a node sorted according to the given sort_mode"""
        children = tree.children(parent_id)
        
        if sort_mode == "none":
            return children
        elif sort_mode == "name":
            return sorted(children, key=lambda node: node.tag.lower())
        elif sort_mode == "date_created":
            def get_date(node):
                try:
                    obj = node.data.get("obj")
                    if obj:
                        return obj.entry_created_date or ""
                except Exception:
                    pass
                return ""
            return sorted(children, key=get_date)
        return children

    def update_properties_panel(self, ctx):
        """Update the properties panel with current node's properties"""
        for child in self.properties_panel_tree.get_children():
            self.properties_panel_tree.delete(child)
        
        if not ctx or not ctx.get("node"):
            self.properties_panel_tree.insert("", "end", values=("No node selected", ""))
            return
        
        node = ctx["node"]
        if node.tag == "SYSTEM":
            self.properties_panel_tree.insert("", "end", values=("Type", "System Root"))
            self.properties_panel_tree.insert("", "end", values=("Sample System", node.data.get("Sample_System", "")))
            info = self.multi_trees.get(ctx.get("system_key"), {})
            access = "Read-only" if info.get("read_only") else "Editable"
            self.properties_panel_tree.insert("", "end", values=("Access", access))
            if info.get("read_only"):
                self.properties_panel_tree.insert("", "end", values=("Opened by", self._owner_description(info)))
                opened_at = (info.get("lock_owner") or {}).get("opened_at")
                if opened_at:
                    self.properties_panel_tree.insert("", "end", values=("Opened at", opened_at))
            return
        
        try:
            obj = node.data.get("obj")
            if not obj:
                return
            
            self.properties_panel_tree.insert("", "end", values=("Type", obj.__class__.__name__))
            self.properties_panel_tree.insert("", "end", values=("ID", "" if getattr(obj, "id", None) is None else str(obj.id)))
            self.properties_panel_tree.insert("", "end", values=("Created", "" if getattr(obj, "entry_created_date", None) is None else str(obj.entry_created_date)))
            self.properties_panel_tree.insert("", "end", values=("Custom Properties", ""), tags=("section_header",))
            
            props = getattr(obj, "properties", {})
            if isinstance(props, dict):
                for k in sorted(props.keys(), key=lambda s: s.lower()):
                    v = props.get(k, None)
                    try:
                        display_v = "" if v is None else (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
                    except Exception:
                        display_v = str(v)
                    
                    tags = ()
                    if display_v and isinstance(display_v, str) and os.path.exists(display_v):
                        tags = ("filepath",)
                    self.properties_panel_tree.insert("", "end", values=(k, display_v), tags=tags)
        except Exception as e:
            self.properties_panel_tree.insert("", "end", values=("Error", str(e)))

    def on_property_double_click(self, event):
        """Handle double-click on properties to open file/folder paths"""
        item_id = self.properties_panel_tree.focus()
        if not item_id:
            return
        
        values = self.properties_panel_tree.item(item_id, "values")
        if len(values) < 2:
            return
        
        prop_value = values[1].strip()
        if prop_value and os.path.exists(prop_value):
            try:
                # Open directory in Explorer, file in default viewer natively on Windows
                os.startfile(prop_value)
                self.refresh_status(f"Opened path: {prop_value}")
            except Exception as e:
                messagebox.showerror("Error", f"Failed to open path: {e}", parent=self.root)

    def _check_clipboard_text_for_property(self):
        """
        Validates clipboard content for pasting into a property field.
        Returns: (is_valid: bool, text_or_error: str)
        """
        has_image = False
        has_text = False
        
        # 1. Check Windows clipboard formats if available via ctypes
        try:
            import ctypes
            user32 = ctypes.windll.user32
            CF_TEXT = 1
            CF_BITMAP = 2
            CF_DIB = 8
            CF_DIBV5 = 17
            CF_TIFF = 6
            CF_UNICODETEXT = 13
            if user32.OpenClipboard(None):
                try:
                    has_text = bool(user32.IsClipboardFormatAvailable(CF_UNICODETEXT) or user32.IsClipboardFormatAvailable(CF_TEXT))
                    has_image = bool(
                        user32.IsClipboardFormatAvailable(CF_BITMAP) or
                        user32.IsClipboardFormatAvailable(CF_DIB) or
                        user32.IsClipboardFormatAvailable(CF_DIBV5) or
                        user32.IsClipboardFormatAvailable(CF_TIFF)
                    )
                finally:
                    user32.CloseClipboard()
        except Exception:
            pass

        if not has_text and has_image:
            return False, "Clipboard contains an image, not text. Cannot paste into a property field."

        # 2. Retrieve text from Tkinter clipboard
        try:
            raw_text = self.root.clipboard_get()
        except Exception:
            if has_image:
                return False, "Clipboard contains an image, not text. Cannot paste into a property field."
            if self.clipboard_node is not None:
                return False, "Clipboard contains a node from the app, not text. To paste the copied node, select a parent in the tree and use 'Paste Node' or Ctrl+V in the tree."
            return False, "Clipboard is empty or does not contain valid text."

        if not isinstance(raw_text, str) or not raw_text.strip():
            return False, "Clipboard text is empty."

        text = raw_text.strip("\r\n")

        # 3. Verify it is NOT a node from the app
        classes = get_sample_classes()
        class_names = tuple(set(classes.keys()) | {"Sample", "Node"})
        trimmed = text.strip()

        # Check repr format, e.g. "Sample(id=...", "Annealing(id=...", "<Sample object...", etc.
        if (trimmed.startswith(class_names) and any(m in trimmed for m in ("id=", "entry_created_date=", "properties="))) or \
           (trimmed.startswith("<") and trimmed.endswith(">") and any(c in trimmed for c in class_names)):
            return False, "Clipboard contains a node from the app, not property text. Cannot paste a node into a property field."

        # Check JSON node format, e.g. {"entry_created_date": ..., "properties": ...} or {"tag": ..., "identifier": ...}
        if trimmed.startswith("{") and trimmed.endswith("}"):
            try:
                data = json.loads(trimmed)
                if isinstance(data, dict):
                    if ("entry_created_date" in data and "properties" in data) or ("tag" in data and "identifier" in data):
                        return False, "Clipboard contains node data from the app, not property text. Cannot paste a node into a property field."
            except Exception:
                pass

        return True, text

    def copy_property_to_clipboard(self, event=None):
        """Copy the text value of the selected property in the Properties panel to the clipboard."""
        item_id = self.properties_panel_tree.focus() or (self.properties_panel_tree.selection()[0] if self.properties_panel_tree.selection() else None)
        if not item_id:
            return "break"
            
        tags = self.properties_panel_tree.item(item_id, "tags") or ()
        if "section_header" in tags:
            return "break"
            
        values = self.properties_panel_tree.item(item_id, "values")
        if not values or len(values) < 2:
            return "break"
            
        prop_key = str(values[0])
        if prop_key in ("No node selected", "Error"):
            return "break"
            
        prop_val = str(values[1])
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(prop_val)
            self.refresh_status(f"Copied property '{prop_key}' value to clipboard.")
        except Exception as e:
            messagebox.showerror("Copy Failed", f"Could not copy to clipboard: {e}", parent=self.root)
            
        return "break"

    def copy_property_key_to_clipboard(self, event=None):
        """Copy the property name/key to the clipboard."""
        item_id = self.properties_panel_tree.focus() or (self.properties_panel_tree.selection()[0] if self.properties_panel_tree.selection() else None)
        if not item_id:
            return "break"
        tags = self.properties_panel_tree.item(item_id, "tags") or ()
        if "section_header" in tags:
            return "break"
        values = self.properties_panel_tree.item(item_id, "values")
        if not values or len(values) < 1:
            return "break"
        prop_key = str(values[0])
        if prop_key in ("No node selected", "Error", "Custom Properties"):
            return "break"
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(prop_key)
            self.refresh_status(f"Copied property name '{prop_key}' to clipboard.")
        except Exception as e:
            messagebox.showerror("Copy Failed", f"Could not copy to clipboard: {e}", parent=self.root)
        return "break"

    def paste_property_from_clipboard(self, event=None):
        """Paste text from the clipboard into the selected property field in the Properties panel."""
        item_id = self.properties_panel_tree.focus() or (self.properties_panel_tree.selection()[0] if self.properties_panel_tree.selection() else None)
        if not item_id:
            messagebox.showwarning("Select Field", "Select a property field to paste into.", parent=self.root)
            return "break"

        tags = self.properties_panel_tree.item(item_id, "tags") or ()
        if "section_header" in tags:
            messagebox.showwarning("Invalid Selection", "Cannot paste into a section header. Please select a property field.", parent=self.root)
            return "break"

        values = self.properties_panel_tree.item(item_id, "values")
        if not values or len(values) < 2:
            return "break"

        prop_key = str(values[0])
        read_only_keys = (
            "Type", "ID", "Created", "Sample System", "Access", "Opened by", "Opened at",
            "No node selected", "Error",
        )
        if prop_key in read_only_keys:
            messagebox.showwarning("Read Only", f"'{prop_key}' is a system attribute and cannot be edited.", parent=self.root)
            return "break"

        # Check current selected node context
        ctx = self._selected_node_context()
        if not ctx or not ctx.get("node") or ctx.get("is_system_root"):
            messagebox.showwarning("Cannot Edit", "Cannot edit properties for this node.", parent=self.root)
            return "break"
        if not self._ensure_tree_writable(ctx["system_key"], "paste into this property"):
            return "break"

        node = ctx["node"]
        obj = node.data.get("obj")
        if not obj or not hasattr(obj, "properties") or not isinstance(obj.properties, dict):
            messagebox.showwarning("Cannot Edit", "Node does not support custom properties.", parent=self.root)
            return "break"

        # Validate clipboard content
        is_valid, text_or_err = self._check_clipboard_text_for_property()
        if not is_valid:
            messagebox.showwarning("Invalid Clipboard", text_or_err, parent=self.root)
            return "break"

        new_val = text_or_err

        # Update the object property
        try:
            obj.properties[prop_key] = new_val
            if prop_key == "date":
                obj.date = new_val
            if hasattr(obj, "log_keys"):
                obj.log_keys()
        except Exception as e:
            messagebox.showerror("Error", f"Failed to set property '{prop_key}': {e}", parent=self.root)
            return "break"

        # Update the treeview item display
        tag_list = []
        if new_val and isinstance(new_val, str) and os.path.exists(new_val):
            tag_list.append("filepath")
        self.properties_panel_tree.item(item_id, values=(prop_key, new_val), tags=tuple(tag_list))

        # Update node text in main tree if applicable
        try:
            node_iid = self._get_treeview_iid(ctx["system_key"], ctx["node_id"])
            if node_iid:
                self.treeview.item(node_iid, text=self.node_text(node))
        except Exception:
            pass

        # Mark unsaved changes and update status
        self.unsaved_changes.add(ctx["system_key"])
        self.refresh_status(f"Pasted text into property '{prop_key}'.")
        return "break"

    def on_properties_right_click(self, event):
        """Show context menu on right click in the Properties panel."""
        clicked_iid = self.properties_panel_tree.identify_row(event.y)
        if clicked_iid:
            self.properties_panel_tree.selection_set(clicked_iid)
            self.properties_panel_tree.focus(clicked_iid)
            
        item_id = self.properties_panel_tree.focus() or (self.properties_panel_tree.selection()[0] if self.properties_panel_tree.selection() else None)
        
        menu = tk.Menu(self.root, tearoff=0)
        
        can_copy = False
        can_paste = False
        
        if item_id:
            tags = self.properties_panel_tree.item(item_id, "tags") or ()
            if "section_header" not in tags:
                values = self.properties_panel_tree.item(item_id, "values")
                if values and len(values) >= 2:
                    k = str(values[0])
                    if k not in ("No node selected", "Error"):
                        can_copy = True
                        ctx = self._selected_node_context()
                        if k not in ("Type", "ID", "Created", "Sample System", "Access", "Opened by", "Opened at") and \
                                ctx and self._is_tree_writable(ctx["system_key"]):
                            can_paste = True

        menu.add_command(
            label="Copy",
            command=self.copy_property_to_clipboard,
            accelerator="Ctrl+C",
            state="normal" if can_copy else "disabled"
        )
        menu.add_command(
            label="Paste",
            command=self.paste_property_from_clipboard,
            accelerator="Ctrl+V",
            state="normal" if can_paste else "disabled"
        )
        menu.add_separator()
        menu.add_command(
            label="Copy Property Name",
            command=self.copy_property_key_to_clipboard,
            state="normal" if can_copy else "disabled"
        )
        
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def copy_to_clipboard(self, event=None):
        """Copy the currently selected node to the internal clipboard"""
        ctx = self._selected_node_context()
        if not ctx:
            messagebox.showwarning("Select", "Select a node to copy first.")
            return
        
        if ctx["is_system_root"]:
            messagebox.showwarning("Not Allowed", "Cannot copy the SYSTEM root node.")
            return
            
        node = ctx["node"]
        obj = node.data.get("obj")
        if not obj:
            messagebox.showerror("Error", "Node has no object data.")
            return
            
        self.clipboard_node = obj
        self.copy_btn.config(text="Paste Node", command=self.paste_from_clipboard)
        self._update_edit_controls(ctx)
        self.refresh_status(f"Copied node {obj.id} to clipboard.")

    def copy_selected_node_id(self, event=None):
        """Copy the identifier of the currently selected node."""
        ctx = self._selected_node_context()
        if not ctx:
            messagebox.showwarning("Select", "Select a node first.", parent=self.root)
            return "break"

        node_id = str(ctx["node_id"])
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(node_id)
            self.refresh_status(f"Copied node ID {node_id} to clipboard.")
        except Exception as exc:
            messagebox.showerror(
                "Copy Failed",
                f"Could not copy the node ID to the clipboard: {exc}",
                parent=self.root,
            )
        return "break"

    def paste_from_clipboard(self, event=None):
        """Paste the copied node into the selected destination(s)"""
        if not self.clipboard_node:
            messagebox.showwarning("Empty", "Clipboard is empty. Copy a node first.")
            return
            
        selections = self.treeview.selection()
        if not selections:
            messagebox.showwarning("Select", "Select a destination parent node first.")
            return
            
        class_name = self.clipboard_node.__class__.__name__
        classes = get_sample_classes()
        cls = classes.get(class_name)
        if not cls:
            messagebox.showerror("Error", f"Class {class_name} not found.")
            return
            
        # Validate that all selected destinations can accept this child
        destinations = []
        read_only_destinations = 0
        for iid in selections:
            payload = self.treeview_index.get(iid)
            if not payload:
                continue
            system_key = payload["system_key"]
            if not self._is_tree_writable(system_key):
                read_only_destinations += 1
                continue
            node_id = payload["node_id"]
            tree = self.multi_trees[system_key]["tree"]
            dest_node = tree.get_node(node_id)
            
            # Check if valid parent
            if dest_node.tag == "SYSTEM":
                destinations.append((tree, node_id, system_key))
            else:
                dest_obj = dest_node.data.get("obj")
                if not dest_obj:
                    continue
                try:
                    permitted = resolve_permitted_children(dest_obj)
                    if class_name in permitted:
                        destinations.append((tree, node_id, system_key))
                except Exception:
                    pass
                    
        if not destinations:
            if read_only_destinations:
                messagebox.showwarning("Read-Only Database", "The selected destination database is read-only.")
            else:
                messagebox.showwarning("Invalid", "None of the selected nodes can accept this child type.")
            return
            
        if len(destinations) < len(selections):
            detail = "Some selected nodes cannot accept this child type."
            if read_only_destinations:
                detail += f" {read_only_destinations} destination(s) are read-only."
            answer = messagebox.askyesno("Partial Match", f"{detail} Paste into the writable valid ones only?")
            if not answer:
                return

        required, custom_props = get_class_schema(class_name)
        cur_props = self.clipboard_node.properties if isinstance(self.clipboard_node.properties, dict) else {}
        
        # Open PropertyEditor with pre-filled values
        existing_keys = sorted(set(custom_props) | set(cur_props.keys()))
        editor = PropertyEditor(self.root, cls, set(existing_keys), required, ok_text="Paste")
        
        try:
            for i, rp in enumerate(required):
                if i < len(editor.rows):
                    kv, vv, _cb = editor.rows[i]
                    kv.set(rp)
                    vv.set(cur_props.get(rp, ""))
        except Exception:
            pass
        
        try:
            opt_props = {k: v for k, v in cur_props.items() if k not in required}
            opt_index = len(required)
            for k, v in opt_props.items():
                if opt_index >= len(editor.rows):
                    editor.add_optional_row()
                kv, vv, _cb = editor.rows[opt_index]
                kv.set(k)
                vv.set(v)
                opt_index += 1
        except Exception:
            pass
            
        try:
            editor.lift()
            editor.focus_force()
            editor.ok_btn.focus_set()
        except Exception:
            pass
            
        self.root.wait_window(editor)
        if editor.result is None:
            return
            
        new_props = editor.result
        
        # Paste into all valid destinations
        systems_to_refresh = set()
        last_new_obj = None
        pasted_count = 0
        for dest_tree, dest_parent_id, dest_system_key in destinations:
            try:
                # Use clone to duplicate
                generated_id = self._generate_node_id(dest_tree, cls)
                new_obj = self.clipboard_node.clone(_generated_id=generated_id, **new_props)
                if hasattr(new_obj, "log_keys"):
                    new_obj.log_keys()
            except Exception as e:
                messagebox.showerror("Error", f"Failed to clone node: {e}")
                continue
                
            dest_tree.create_node(tag=class_name,
                                identifier=new_obj.id,
                                parent=dest_parent_id,
                                data={"obj": new_obj})
            self.unsaved_changes.add(dest_system_key)
            systems_to_refresh.add(dest_system_key)
            last_new_obj = new_obj
            pasted_count += 1
            
        for system_key in systems_to_refresh:
            self._refresh_after_tree_change(system_key=system_key, focus_node_id=last_new_obj.id if last_new_obj else None)
            
        self.refresh_status(f"Pasted {class_name} into {pasted_count} destination(s).")
        
        # Reset copy button and clipboard
        self.clipboard_node = None
        self.copy_btn.config(text="Copy Node", command=self.copy_to_clipboard)
        self._update_edit_controls(self._selected_node_context())

    def on_closing(self):
        if not getattr(self, "unsaved_changes", set()):
            self._release_all_tree_locks()
            self.root.destroy()
            return
        answer = messagebox.askyesnocancel("Quit", "You have unsaved changes. 'Yes' to save and archive them, or 'No' to discard.")
        if answer is True:  # Yes
            if self._save_archive_and_close(all_unsaved=True):
                self.root.destroy()
        elif answer is False:  # No
            self._release_all_tree_locks()
            self.root.destroy()
        else:  # Cancel
            pass

    def _clear_workspace(self):
        self._release_all_tree_locks()
        self.multi_trees = {}
        self.treeview_index = {}
        self.treeview_system_iids = {}
        self.treeview.delete(*self.treeview.get_children())
        self.parent_label_var.set("-")
        self.class_cb['values'] = []
        self.class_var.set("")
        self.rainbow_active = False
        if hasattr(self, 'unsaved_changes'):
            self.unsaved_changes.clear()
        self.update_last_trees_cache()

    def _release_all_tree_locks(self):
        for info in getattr(self, "multi_trees", {}).values():
            self._release_tree_lock(info)

    def _selected_node_context(self):
        sel = self.treeview.selection()
        if not sel:
            return None
        tv_iid = sel[0]

        payload = self.treeview_index.get(tv_iid)
        if not payload:
            return None
        system_key = payload["system_key"]
        node_id = payload["node_id"]
        system_info = self.multi_trees.get(system_key)
        if not system_info:
            return None
        tree = system_info["tree"]
        node = tree.get_node(node_id)
        if node is None:
            return None
        return {
            "tree": tree,
            "node": node,
            "node_id": node_id,
            "system_key": system_key,
            "file": system_info["file"],
            "read_only": system_info.get("read_only", False),
            "lock_owner": system_info.get("lock_owner", {}),
            "is_system_root": node_id == tree.root,
            "tv_iid": tv_iid,
        }

    def _get_treeview_iid(self, system_key, node_id):
        root_iid = self.treeview_system_iids.get(system_key)
        if not root_iid:
            return None
        tree = self.multi_trees[system_key]["tree"]
        if node_id == tree.root:
            return root_iid
        return f"{root_iid}::{node_id}"

    def _get_open_states(self):
        states = {}
        if getattr(self, "treeview", None) is None:
            return states
        def traverse(item):
            try:
                states[item] = self.treeview.item(item, "open")
            except Exception:
                pass
            for child in self.treeview.get_children(item):
                traverse(child)
        for item in self.treeview.get_children(""):
            traverse(item)
        return states

    def _refresh_after_tree_change(self, system_key=None, focus_node_id=None):
        states = self._get_open_states()
        self.populate_treeview(expand_system_key=system_key, focus_node_id=focus_node_id, restore_states=states)

    def _hide_discover_button(self):
        if self.discover_btn:
            try:
                self.discover_btn.pack_forget()
            except Exception:
                try:
                    self.discover_btn.destroy()
                except Exception:
                    pass
            self.discover_btn = None

    def create_new_tree(self):
        sample_system = simpledialog.askstring("Sample System", "Sample System:", parent=self.root)
        if not sample_system:
            return
            
        from database_GUI import TREE_STORAGE_DIR
        filename = filedialog.asksaveasfilename(
            initialdir=TREE_STORAGE_DIR,
            initialfile=f"{sample_system}.json",
            defaultextension=".json",
            filetypes=[("JSON Files", "*.json")],
            title="Save New Tree As",
            parent=self.root
        )
        if not filename:
            return

        normalized = os.path.normcase(os.path.abspath(filename))
        if any(os.path.normcase(os.path.abspath(info.get("file", ""))) == normalized for info in self.multi_trees.values()):
            messagebox.showwarning("Already Open", "That database is already open in this application.", parent=self.root)
            return

        database_lock = DatabaseFileLock(filename)
        if not database_lock.acquire():
            lock_info = {
                "file": filename,
                "lock_owner": database_lock.owner_metadata,
                "read_only_reason": database_lock.reason,
            }
            messagebox.showwarning(
                "Cannot Create Database",
                "The selected file cannot be opened for editing. It was not overwritten.\n\n"
                + self._read_only_details(lock_info),
                parent=self.root,
            )
            return
            
        import treelib
        import json
        
        tree = treelib.Tree()
        root_id = "SYSTEM"
        tree.create_node(
            tag="SYSTEM", 
            identifier=root_id, 
            data={"Sample_System": sample_system, "sort_mode": "none"}
        )
            
        try:
            atomic_write_json(
                filename,
                {"root": {"id": "SYSTEM", "sample_system": sample_system}, "nodes": []},
                indent=2,
            )
            fingerprint = file_fingerprint(filename)
        except Exception as exc:
            database_lock.release()
            messagebox.showerror("Error", f"Failed to create database: {exc}", parent=self.root)
            return
            
        key = f"{len(self.multi_trees):04d}_{os.path.basename(filename)}"
        self.multi_trees[key] = {
            "tree": tree,
            "file": filename,
            "label": sample_system if sample_system else os.path.basename(filename),
            "database_lock": database_lock,
            "read_only": False,
            "read_only_reason": "",
            "lock_owner": database_lock.owner_metadata,
            "fingerprint": fingerprint,
        }
        self.sort_state[key] = "none"
        
        self.sort_var.set("none")
        self._hide_discover_button()
        self.refresh_status(f"Created new tree: {os.path.basename(filename)}")
        self.update_last_trees_cache()
        self.populate_treeview()

    def load_tree(self):
        filename = filedialog.askopenfilename(
            initialdir=TREE_STORAGE_DIR,
            filetypes=[("JSON Files", "*.json")],
            title="Load Tree")
        if not filename:
            return
        self._load_multiple_specific_trees([filename])

    def load_all_trees(self):
        files = []
        try:
            for name in sorted(os.listdir(TREE_STORAGE_DIR)):
                path = os.path.join(TREE_STORAGE_DIR, name)
                if not os.path.isfile(path):
                    continue
                if not name.lower().endswith(".json"):
                    continue
                files.append(path)
        except Exception as e:
            messagebox.showerror("Error", f"Failed to scan databases folder: {e}")
            return

        if not files:
            messagebox.showwarning("No Trees", "No JSON tree files found in databases folder.")
            return

        self._load_multiple_specific_trees(files)

    def load_multiple_trees(self):
        filenames = filedialog.askopenfilenames(
            initialdir=TREE_STORAGE_DIR,
            filetypes=[("JSON Files", "*.json")],
            title="Load Multiple Trees")
        if not filenames:
            return
        self._load_multiple_specific_trees(filenames)

    def _get_selected_systems(self):
        selected = self.treeview.selection()
        if not selected:
            return set()
            
        systems = set()
        for iid in selected:
            curr_iid = iid
            while True:
                parent = self.treeview.parent(curr_iid)
                if not parent:
                    break
                curr_iid = parent
            
            system_key = None
            for key, top_iid in self.treeview_system_iids.items():
                if top_iid == curr_iid:
                    system_key = key
                    break
            
            if not system_key:
                system_key = self.treeview_index.get(iid, {}).get("system_key")
            
            if system_key and system_key in self.multi_trees:
                systems.add(system_key)
        return systems

    def close_selected_trees(self):
        systems_to_close = self._get_selected_systems()
        if not systems_to_close:
            messagebox.showwarning("Close Trees", "No node selected. Please select nodes from the trees you want to close.")
            return

        for system_key in systems_to_close:
            info = self.multi_trees[system_key]
            
            # Only prompt if there are actually unsaved changes
            if system_key in getattr(self, "unsaved_changes", set()):
                ans = messagebox.askyesnocancel("Close Tree", f"Save and archive '{info.get('label', system_key)}' before closing?")
                if ans is None:
                    return # Abort entire closing operation
                if ans:
                    try:
                        tree = info["tree"]
                        filepath = info["file"]
                        sort_mode = self.sort_state.get(system_key, "none")
                        if not self._save_system(system_key):
                            return
                        
                        archive_dir = os.path.join(os.path.dirname(filepath) if filepath else TREE_STORAGE_DIR, "archive")
                        os.makedirs(archive_dir, exist_ok=True)
                        ts = datetime.now().strftime("%y%m%d")
                        base = os.path.basename(filepath)
                        root, ext = os.path.splitext(base)
                        out_name = f"{root}_{ts}{ext}" if ext else f"{root}_{ts}"
                        out_path = os.path.join(archive_dir, out_name)
                        serialize_tree(tree, out_path, sort_mode=sort_mode)
                        self._archive_to_secondary(tree, out_name, sort_mode)
                    except Exception as e:
                        messagebox.showerror("Error", f"Failed to save/archive tree: {e}")
                        return

            self._release_tree_lock(info)
            del self.multi_trees[system_key]
            if system_key in self.sort_state:
                del self.sort_state[system_key]
            self.unsaved_changes.discard(system_key)
            
        self.update_last_trees_cache()
        self.populate_treeview()
        self.refresh_status(f"Closed {len(systems_to_close)} tree(s).")

    def collapse_all_trees(self):
        def _collapse(item):
            self.treeview.item(item, open=False)
            for child in self.treeview.get_children(item):
                _collapse(child)
        for item in self.treeview.get_children():
            _collapse(item)

    def expand_all_trees(self):
        def _expand(item):
            self.treeview.item(item, open=True)
            for child in self.treeview.get_children(item):
                _expand(child)
        for item in self.treeview.get_children():
            _expand(item)

    def import_legacy_keys(self):
        import json
        import os
        from database_classes import DATABASE_STRUCTURE_FILE
        
        legacy_dir = filedialog.askdirectory(title="Select Folder containing database_keys.txt and required_properties.txt")
        if not legacy_dir: return
        
        db_keys_file = os.path.join(legacy_dir, "database_keys.txt")
        req_props_file = os.path.join(legacy_dir, "required_properties.txt")
        
        if not os.path.exists(db_keys_file) and not os.path.exists(req_props_file):
            messagebox.showinfo("Info", "No legacy files found in that directory.")
            return
            
        new_classes = set()

        def apply(schema):
            if os.path.exists(req_props_file):
                with open(req_props_file, 'r', encoding='utf-8') as f:
                    for line in f:
                        line = line.strip()
                        if not line or ':' not in line:
                            continue
                        cls_name, props = line.split(':', 1)
                        cls_name = cls_name.strip()
                        keys = [k.strip() for k in props.split(',') if k.strip()]
                        if cls_name.startswith("__"):
                            continue
                        if cls_name not in schema:
                            schema[cls_name] = {"base": "Sample", "required": [], "custom": [], "permitted_children": []}
                            new_classes.add(cls_name)
                        for key in keys:
                            if key not in schema[cls_name]["required"] and key not in schema[cls_name]["custom"]:
                                schema[cls_name]["required"].append(key)

            if os.path.exists(db_keys_file):
                with open(db_keys_file, 'r', encoding='utf-8') as f:
                    known_classes = sorted(schema_class_names(schema), key=len, reverse=True)
                    for line in f:
                        line = line.strip()
                        if not line or '_' not in line:
                            continue
                        matched_cls = None
                        matched_prop = None
                        for known_class in known_classes:
                            if line.startswith(known_class + '_'):
                                matched_cls = known_class
                                matched_prop = line[len(known_class) + 1:]
                                break
                        if not matched_cls:
                            matched_cls, matched_prop = line.rsplit('_', 1)
                            matched_cls = matched_cls.strip()
                            matched_prop = matched_prop.strip()
                        if matched_cls.startswith("__"):
                            continue
                        if matched_cls not in schema:
                            schema[matched_cls] = {"base": "Sample", "required": [], "custom": [], "permitted_children": []}
                            new_classes.add(matched_cls)
                        if matched_prop not in schema[matched_cls]["required"] and matched_prop not in schema[matched_cls]["custom"]:
                            schema[matched_cls]["custom"].append(matched_prop)

        try:
            update_database_structure(apply)
        except Exception as exc:
            messagebox.showerror("Import Failed", f"Could not update database_structure.json:\n{exc}", parent=self.root)
            return
            
        import database_classes
        if hasattr(database_classes, "create_class_from_schema"):
            for cls_name in new_classes:
                database_classes.create_class_from_schema(cls_name)

        if new_classes:
            msg = f"Legacy keys imported successfully.\n\nThe following unknown classes were found and defaulted to 'Sample' with no children:\n{', '.join(new_classes)}\n\nPlease update their base and permitted children in the JSON or Structure Browser."
            messagebox.showwarning("Import Complete", msg)
        else:
            messagebox.showinfo("Import Complete", "Legacy keys merged successfully into existing structure.")
            
    def _save_system(self, system_key):
        info = self.multi_trees.get(system_key)
        if not info:
            return False
        if not self._ensure_tree_writable(system_key, "save this database"):
            return False

        database_lock = info.get("database_lock")
        if not database_lock or not database_lock.is_owned():
            reason = "The application no longer owns this database's edit lock."
            self._mark_tree_read_only(system_key, reason)
            messagebox.showerror(
                "Database Lock Lost",
                f"{os.path.basename(info['file'])} was not saved.\n\n{reason}\n"
                "Your in-memory changes have been retained, but this tree is now read-only.",
                parent=self.root,
            )
            return False

        try:
            current_fingerprint = file_fingerprint(info["file"])
        except Exception as exc:
            messagebox.showerror(
                "Save Conflict",
                f"Could not verify {os.path.basename(info['file'])} before saving:\n{exc}\n\n"
                "The database was not overwritten.",
                parent=self.root,
            )
            return False

        if current_fingerprint != info.get("fingerprint"):
            reason = "The database file changed on disk after it was loaded."
            self._mark_tree_read_only(system_key, reason)
            messagebox.showerror(
                "Save Conflict",
                f"{os.path.basename(info['file'])} was modified outside this application.\n\n"
                "The database was not overwritten. Your in-memory changes remain visible, "
                "but the tree is now read-only; close and reopen it to load the disk version.",
                parent=self.root,
            )
            return False

        try:
            sort_mode = self.sort_state.get(system_key, "none")
            serialize_tree(info["tree"], info["file"], sort_mode=sort_mode)
            info["fingerprint"] = file_fingerprint(info["file"])
        except Exception as exc:
            messagebox.showerror(
                "Save Failed",
                f"Failed to save {os.path.basename(info['file'])}:\n{exc}\n\n"
                "The previous database file was left intact.",
                parent=self.root,
            )
            return False

        self.unsaved_changes.discard(system_key)
        return True

    def save_tree(self, all_unsaved=False):
        if not self.multi_trees:
            messagebox.showwarning("Save", "No trees to save.")
            return set()
            
        unsaved = getattr(self, "unsaved_changes", set())
        
        if all_unsaved:
            systems_to_save = {key for key in unsaved if key in self.multi_trees}
            selected_systems = set(self.multi_trees)
        else:
            selected_systems = self._get_selected_systems()
            if not selected_systems:
                messagebox.showwarning("Save", "No tree selected. Please select a tree to save.")
                return set()
            systems_to_save = selected_systems.intersection(unsaved)
            
        if not systems_to_save:
            read_only_count = sum(
                1 for key in selected_systems
                if self.multi_trees.get(key, {}).get("read_only")
            )
            if read_only_count:
                self.refresh_status("Selected read-only tree(s) cannot be saved; there are no writable unsaved changes.")
            else:
                self.refresh_status("No unsaved changes to save in the selected tree(s).")
            return set()
            
        saved_systems = set()
        for system_key in list(systems_to_save):
            if self._save_system(system_key):
                saved_systems.add(system_key)
                
        failed = len(systems_to_save) - len(saved_systems)
        if failed:
            self.refresh_status(f"Saved {len(saved_systems)} tree(s); {failed} tree(s) were not saved.")
        else:
            self.refresh_status(f"Saved {len(saved_systems)} tree(s).")
        return saved_systems

    def _save_tree_shortcut(self, event=None):
        self.save_tree()
        return "break"
    
    # ---------- Discover Required Properties Option (integrated into GUI) ----------
    def _on_discover_click(self):
        try:
            discover_required_properties()
        except NameError:
            messagebox.showerror("Error", "discover_required_properties is not available.")
            return
        except Exception as e:
            messagebox.showerror("Error", f"Failed to discover required properties: {e}")
            return
        try:
            self.discover_btn.destroy()
        except Exception:
            pass
        self.discover_btn = None
        messagebox.showinfo("Discovered", "Required properties were successfully discovered.")

    
    # ---------- Build the treeview display ----------
    def rainbow_colours(self):
        return [
            "#000000",  # black
            "#FF0000",  # red
            "#FF7F00",  # orange
            "#00FF00",  # green
            "#00FFFF",  # cyan
            "#0000FF",  # blue
            "#7F00FF",  # violet
            "#FFBF00",  # amber
            "#BFFF00",  # chartreuse
            "#00FF80",  # aquamarine
            "#0080FF",  # azure
            "#4000FF",  # indigo
            "#FF00BF",  # rose
        ]



    def toggle_rainbow_mode(self):
        if not self.multi_trees:
            messagebox.showinfo("Rainbow Mode", "Load a tree first.")
            return
        states = self._get_open_states()
        if not self.rainbow_active:
            self.rainbow_active = True
            self.populate_treeview(restore_states=states)
        else:
            self.rainbow_active = False
            self.populate_treeview(restore_states=states)

    def populate_treeview(self, expand_system_key=None, focus_node_id=None, restore_states=None):
        if restore_states is None:
            restore_states = {}

        self.treeview.delete(*self.treeview.get_children())
        self.treeview_index = {}
        self.treeview_system_iids = {}

        if not self.multi_trees:
            return


        def add_node(system_key, tree, node_id, parent_iid, expand_this_system, depth, system_sort_mode):
            node = tree.get_node(node_id)
            node_iid = self._get_treeview_iid(system_key, node_id)
            if node_iid is None or node is None:
                return
            tags = ()
            if self.rainbow_active:
                color_tag = f"rainbow_{depth % len(self.rainbow_colours())}"
                tags = (color_tag,)
                try:
                    self.treeview.tag_configure(color_tag, foreground=self.rainbow_colours()[depth % len(self.rainbow_colours())])
                except Exception:
                    pass
            else:
                parent = tree.parent(node_id)
                try:
                    if parent is not None and parent.identifier == tree.root and node.tag != "SYSTEM":
                        tags = ("system_child",)
                except Exception:
                    tags = ()
            self.treeview.insert(parent_iid, "end", iid=node_iid, text=self.node_text(node), tags=tags)
            
            if node_iid in restore_states:
                is_open = restore_states[node_iid]
            else:
                is_open = bool(expand_this_system)
            self.treeview.item(node_iid, open=is_open)
            self.treeview_index[node_iid] = {"system_key": system_key, "node_id": node_id}
            for child in self.get_sort_children(tree, node_id, sort_mode=system_sort_mode):
                add_node(system_key, tree, child.identifier, node_iid, expand_this_system, depth + 1, system_sort_mode)

        try:
            self.treeview.tag_configure("system_child", foreground="red")
            self.treeview.tag_configure("read_only", foreground="#666666")
        except Exception:
            pass

        for system_key in sorted(self.multi_trees.keys()):
            info = self.multi_trees[system_key]
            system_sort_mode = self.sort_state.get(system_key, self.sort_var.get())
            tree = info["tree"]
            root_node = tree.get_node(tree.root)
            top_iid = f"SYS::{system_key}"
            self.treeview_system_iids[system_key] = top_iid
            label = info.get("label", "")
            display_name = label if label else "SYSTEM"
            top_text = f"{self.node_text(root_node)} - {os.path.basename(info['file'])}"
            if root_node and root_node.data.get("Sample_System"):
                top_text = f"SYSTEM ({display_name}) - {os.path.basename(info['file'])}"
            if info.get("read_only"):
                top_text += " [READ-ONLY]"
            top_tags = ()
            if self.rainbow_active:
                top_color_tag = "rainbow_0"
                top_tags = (top_color_tag,)
                try:
                    self.treeview.tag_configure(top_color_tag, foreground=self.rainbow_colours()[0])
                except Exception:
                    pass
            elif info.get("read_only"):
                top_tags = ("read_only",)
            self.treeview.insert("", "end", iid=top_iid, text=top_text, tags=top_tags)
            
            if top_iid in restore_states:
                is_open = restore_states[top_iid]
            else:
                is_open = bool(expand_system_key and expand_system_key == system_key)
            self.treeview.item(top_iid, open=is_open)
            self.treeview_index[top_iid] = {"system_key": system_key, "node_id": tree.root}
            for child in self.get_sort_children(tree, tree.root, sort_mode=system_sort_mode):
                add_node(system_key, tree, child.identifier, top_iid, expand_system_key and expand_system_key == system_key, 1, system_sort_mode)

        if focus_node_id and expand_system_key:
            tree = self.multi_trees.get(expand_system_key, {}).get("tree")
            if tree:
                path = []
                cur = focus_node_id
                while True:
                    node = tree.get_node(cur)
                    if node is None:
                        break
                    path.append(cur)
                    parent = tree.parent(cur)
                    if parent is None:
                        break
                    cur = parent.identifier
                for nid in reversed(path):
                    iid = self._get_treeview_iid(expand_system_key, nid)
                    if iid:
                        try:
                            self.treeview.item(iid, open=True)
                        except Exception:
                            pass
                target_iid = self._get_treeview_iid(expand_system_key, focus_node_id)
                if target_iid:
                    try:
                        self.treeview.selection_set(target_iid)
                        self.treeview.see(target_iid)
                    except Exception:
                        pass


    def node_text(self, node):
        ''' Generate display text for a tree node '''
        tag = node.tag
        if tag == "SYSTEM":
            text = f"SYSTEM ({node.data.get('Sample_System')})"
        else:
            obj = node.data["obj"]
            text = f"{tag} [{obj.id}]"
            # append material and/or name properties if present
            # Find material
            mat = None
            try:
                props = getattr(obj, "properties", {})
                if isinstance(props, dict):
                    mat = props.get("material")
                if mat is None:
                    mat = getattr(obj, "material", None)
            except Exception:
                mat = None
            if mat not in (None, ""):
                mattext = f": {mat}"
            else:
                mattext = ""
            # Find name
            nam = None
            try:
                props = getattr(obj, "properties", {})
                if isinstance(props, dict):
                    nam = props.get("name")
                if nam is None:
                    nam = getattr(obj, "name", None)
            except Exception:
                nam = None
            if nam not in (None, ""):
                namtext = f" ({nam})"
            else:
                namtext = ""
            # If material indicates a calibration chip, show raw sputter values (no added units)
            caltext = ""
            try:
                props = getattr(obj, "properties", {})
                if isinstance(props, dict) and mat and "calibration" in str(mat).lower():
                    sc = props.get("sputter_current")
                    sf = props.get("sputter_flow")
                    parts = []
                    if sc not in (None, ""):
                        parts.append(str(sc))
                    if sf not in (None, ""):
                        parts.append(str(sf))
                    if parts:
                        caltext = f" ({', '.join(parts)})"
            except Exception:
                caltext = ""
            text += mattext + caltext + namtext
            # Special cases for certain classes to append extra info
            try:
                if obj.__class__.__name__ == "Annealing":
                    props = getattr(obj, "properties", {})
                    if isinstance(props, dict):
                        temp = props.get("temperature_C")
                        if temp not in (None, ""):
                            text += f" ({temp}\u00B0C)"
                if obj.__class__.__name__ == "Micromechanical_testing":
                    props = getattr(obj, "properties", {})
                    if isinstance(props, dict):
                        test_type = props.get("test_type")
                        if test_type not in (None, ""):
                            text += f" ({test_type})"
                if obj.__class__.__name__ == "XRay_analysis":
                    props = getattr(obj, "properties", {})
                    if isinstance(props, dict):
                        mode = props.get("mode")
                        if mode not in (None, ""):
                            text += f" ({mode})"
            except Exception:
                pass
        return text
    
    def edit_node(self):
        ctx = self._selected_node_context()
        if not ctx:
            messagebox.showwarning("Select", "Select a node first.")
            return
        if not self._ensure_tree_writable(ctx["system_key"], "edit this node"):
            return
        node_id = ctx["node_id"]
        node = ctx["node"]
        tree_obj = ctx["tree"]
        if node is None:
            messagebox.showerror("Error", "Selected node not found in tree.")
            return
        if node.tag == "SYSTEM":
            messagebox.showwarning("Edit", "SYSTEM node cannot be edited.")
            return

        obj = node.data.get("obj")
        if obj is None:
            messagebox.showerror("Error", "No object data for selected node.")
            return

        class_name = node.tag
        cls = obj.__class__

        required, custom_props = get_class_schema(class_name)

        # Include current object's property keys as available existing keys
        cur_props = obj.properties if isinstance(obj.properties, dict) else {}
        existing_keys = sorted(set(custom_props) | set(cur_props.keys()))
        editor = PropertyEditor(self.root, cls, set(existing_keys), required)

        # Prefill required rows with current values
        try:
            for i, rp in enumerate(required):
                if i < len(editor.rows):
                    kv, vv, _cb = editor.rows[i]
                    kv.set(rp)
                    vv.set(cur_props.get(rp, ""))
        except Exception:
            pass

        # Prefill optional rows with remaining current properties
        try:
            opt_props = {k: v for k, v in cur_props.items() if k not in required}
            opt_index = len(required)
            for k, v in opt_props.items():
                if opt_index >= len(editor.rows):
                    editor.add_optional_row()
                kv, vv, _cb = editor.rows[opt_index]
                kv.set(k)
                vv.set(v)
                opt_index += 1
        except Exception:
            pass

        self.root.wait_window(editor)
        if editor.result is None:
            return

        new_props = editor.result
        try:
            # Try to set properties back onto object
            if hasattr(obj, "properties"):
                obj.properties = new_props
            else:
                setattr(obj, "properties", new_props)
            if hasattr(obj, "log_keys"):
                obj.log_keys()
        except Exception as e:
            messagebox.showerror("Error", f"Failed to update properties: {e}")
            return

        # Refresh treeview to reflect any changes
        self._refresh_after_tree_change(system_key=ctx["system_key"], focus_node_id=node_id)
        self.unsaved_changes.add(ctx["system_key"])
        self.refresh_status(f"Edited {class_name} node in {os.path.basename(ctx['file'])}.")

    def _save_archive_and_close(self, all_unsaved=False):
        if not self.multi_trees:
            return True

        close_candidates = set(self.multi_trees) if all_unsaved else self._get_selected_systems()
        if not close_candidates:
            messagebox.showwarning("Close Trees", "No tree selected.", parent=self.root)
            return False
        dirty_candidates = close_candidates.intersection(self.unsaved_changes)
        saved_systems = self.save_tree(all_unsaved=all_unsaved)
        if saved_systems is None:
            return False
        if dirty_candidates.difference(saved_systems):
            return False
            
        # Monthly rolling backup of database_structure.json
        try:
            import shutil
            archive_dir = os.path.join(TREE_STORAGE_DIR, "archive")
            os.makedirs(archive_dir, exist_ok=True)
            ts_month = datetime.now().strftime("%m%Y")
            struct_archive_name = f"database_structure_{ts_month}.json"
            
            if os.path.exists(DATABASE_STRUCTURE_FILE):
                # 1. Primary archive location
                struct_archive_path = os.path.join(archive_dir, struct_archive_name)
                shutil.copy2(DATABASE_STRUCTURE_FILE, struct_archive_path)
                
                # 2. Secondary backup location (if specified)
                cache = self.load_cache()
                sec_path = cache.get("secondary_backup_path")
                if sec_path and os.path.isdir(sec_path):
                    sec_archive_path = os.path.join(sec_path, struct_archive_name)
                    shutil.copy2(DATABASE_STRUCTURE_FILE, sec_archive_path)
        except Exception:
            pass
            
        archive_dir = os.path.join(TREE_STORAGE_DIR, "archive")
        os.makedirs(archive_dir, exist_ok=True)
        ts = datetime.now().strftime("%y%m%d")
        try:
            for system_key in saved_systems:
                if system_key in self.multi_trees:
                    info = self.multi_trees[system_key]
                    sort_mode = self.sort_state.get(system_key, "none")
                    base = os.path.basename(info["file"])
                    root, ext = os.path.splitext(base)
                    out_name = f"{root}_{ts}{ext}" if ext else f"{root}_{ts}"
                    out_path = os.path.join(archive_dir, out_name)
                    serialize_tree(info["tree"], out_path, sort_mode=sort_mode)
                    self._archive_to_secondary(info["tree"], out_name, sort_mode)
                    
            if all_unsaved:
                self._clear_workspace()
            else:
                for system_key in list(close_candidates):
                    if system_key in self.multi_trees:
                        self._release_tree_lock(self.multi_trees[system_key])
                        del self.multi_trees[system_key]
                    if system_key in self.sort_state:
                        del self.sort_state[system_key]
                    self.unsaved_changes.discard(system_key)
                self.populate_treeview()
            self.refresh_status("Ready")
            return True
        except Exception as e:
            messagebox.showerror("Error", f"Failed to archive trees: {e}")
            return False

    def _save_archive_and_close_shortcut(self, event=None):
        self._save_archive_and_close()
        return "break"

    def on_select(self, _event):
        ctx = self._selected_node_context()
        if not ctx:
            self.parent_label_var.set("-")
            self.class_cb['values'] = []
            self.class_var.set("")
            self.update_properties_panel(None)
            self._update_edit_controls(None)
            return
        tree_name = os.path.splitext(os.path.basename(ctx['file']))[0]
        parent_label = f"{tree_name}: {ctx['node_id']}"
        if self.multi_trees.get(ctx["system_key"], {}).get("read_only"):
            parent_label += " [READ-ONLY]"
        self.parent_label_var.set(parent_label)
        self.populate_child_class_options(ctx["tree"], ctx["node_id"])
        self.update_properties_panel(ctx)
        self._update_edit_controls(ctx)

    def populate_child_class_options(self, tree_obj, parent_id):
        if parent_id == tree_obj.root:
            # root can have any top-level sample
            classes = sorted(get_sample_classes().keys())
        else:
            parent_node = tree_obj.get_node(parent_id)
            parent_obj = parent_node.data["obj"]
            permitted = resolve_permitted_children(parent_obj)
            # Convert to only those classes actually available
            classes_available = get_sample_classes()
            classes = [c for c in permitted if c in classes_available]
        self.class_cb['values'] = classes
        if classes:
            self.class_var.set(classes[0])
        else:
            self.class_var.set("")

    def add_child_node(self, proposal=None):
        ctx = self._selected_node_context()
        if not ctx:
            messagebox.showwarning("Select", "Select a parent node first.")
            return
        if not self._ensure_tree_writable(ctx["system_key"], "create a child node"):
            return
        tree_obj = ctx["tree"]
        parent_id = ctx["node_id"]
        class_name = proposal.get("class", "") if proposal else self.class_var.get()
        if not class_name:
            messagebox.showwarning("Class", "No child class available.")
            return
        permitted = list(self.class_cb["values"])
        if class_name not in permitted:
            messagebox.showerror(
                "TINSEL Proposal",
                f"{class_name!r} is not a permitted child of {parent_id!r}.\n\n"
                f"Permitted classes: {', '.join(permitted) or 'none'}",
                parent=self.root,
            )
            return
        classes = get_sample_classes()
        cls = classes[class_name]

        # Do not allow Processing_Step (or its subclasses) as direct children of the top Sample System node
        try:
            root_id = tree_obj.root
            base_ps = globals().get("Processing_Step")
            # fallback: search globals for a class named "Processing_Step"
            if base_ps is None:
                for obj in globals().values():
                    if inspect.isclass(obj) and obj.__name__ == "Processing_Step":
                        base_ps = obj
                        break
            if parent_id == root_id and base_ps and inspect.isclass(base_ps) and issubclass(cls, base_ps):
                messagebox.showwarning("Not allowed", "Processing Steps cannot be direct children of the top Sample System node.")
                return
        except Exception:
            pass

        required, custom_props = get_class_schema(class_name)

        # Collect existing keys for dropdown
        existing_keys = sorted(set(custom_props))
        initial = dict(proposal.get("properties", {})) if proposal else {}
        if proposal and proposal.get("label"):
            candidate_keys = set(required) | set(custom_props)
            for label_key in ("sample_name", "name", "label"):
                if label_key in candidate_keys and label_key not in initial:
                    initial[label_key] = proposal["label"]
                    break
        editor = PropertyEditor(self.root, cls, set(existing_keys), required,
                                ok_text="OK", initial_properties=initial)
        self.root.wait_window(editor)
        if editor.result is None:
            return
        kwargs = editor.result
        try:
            generated_id = self._generate_node_id(tree_obj, cls)
            obj = cls(_generated_id=generated_id, **kwargs)
            if hasattr(obj, "log_keys"):
                obj.log_keys()
        except Exception as e:
            messagebox.showerror("Error", f"Failed to create instance: {e}")
            return
        tree_obj.create_node(tag=class_name,
                      identifier=obj.id,
                      parent=parent_id,
                      data={"obj": obj})
        self._refresh_after_tree_change(system_key=ctx["system_key"], focus_node_id=obj.id)
        self.unsaved_changes.add(ctx["system_key"])
        self.refresh_status(f"Added {class_name} node in {os.path.basename(ctx['file'])}.")

    def open_new_child_proposal(self, proposal):
        """Validate and open an unsaved child form; only Save Tree writes the database."""
        if not isinstance(proposal, dict):
            messagebox.showerror("TINSEL Proposal", "The proposal is not a JSON object.", parent=self.root)
            return
        parent = str(proposal.get("parent_external_id", "")).strip()
        ctx = self._selected_node_context()
        if not ctx or str(ctx.get("node_id", "")) != parent:
            if not self.select_node_by_id(parent):
                messagebox.showerror("TINSEL Proposal", f"Proposed parent {parent!r} was not found.", parent=self.root)
                return
            ctx = self._selected_node_context()
        if not ctx:
            return
        if not self._ensure_tree_writable(ctx["system_key"], "prepare this proposed child"):
            return
        self.populate_child_class_options(ctx["tree"], ctx["node_id"])
        self.add_child_node(proposal=proposal)

    def delete_node(self):
        ctx = self._selected_node_context()
        if not ctx:
            messagebox.showwarning("Select", "Select a node to delete first.")
            return
        if not self._ensure_tree_writable(ctx["system_key"], "delete this node"):
            return

        if ctx["is_system_root"]:
            messagebox.showwarning("Not Allowed", "Cannot delete the SYSTEM root node.")
            return

        node = ctx["node"]
        class_name = node.tag
        node_label = node.tag
        answer = messagebox.askyesno(
            "Confirm Delete",
            f"Delete selected node '{node_label}' and all its subnodes?",
            parent=self.root
        )
        if not answer:
            return

        tree_obj = ctx["tree"]
        try:
            tree_obj.remove_subtree(node.identifier)
        except Exception as e:
            messagebox.showerror("Error", f"Failed to delete node: {e}")
            return

        self._refresh_after_tree_change(system_key=ctx["system_key"])
        self.unsaved_changes.add(ctx["system_key"])
        self.refresh_status(f"Deleted {class_name} node from {os.path.basename(ctx['file'])}.")

    # ---------- Search Property Window ----------
    def search_property(self):
        gui = self
        # Pop-up window for property search
        class SearchWindow(tk.Toplevel):
            def __init__(self, master, treeview):
                super().__init__(master)
                self.title("Search Property")
                self.geometry("700x450")
                self.attributes('-topmost', True)
                self.treeview = treeview
                self.result_entries = []
                self._search_after_id = None

                self.search_sources = [
                    (system_key, gui.multi_trees[system_key]["tree"]) for system_key in sorted(gui.multi_trees.keys())
                ]

                frame = ttk.Frame(self)
                frame.pack(fill="both", expand=True, padx=10, pady=10)

                # Load node types
                nodes_types = ['<Any Type>']
                try:
                    schema = load_database_structure()
                    for cls_key in schema_class_names(schema):
                        if cls_key not in ['Processing_Step', 'Sample']:
                            nodes_types.append(cls_key)
                except Exception:
                    pass
                nodes_types = sorted(list(set(nodes_types)))

                self.additional_keys = ['id', 'entry_created_date']

                # Fetch keys directly from schema
                def get_schema_keys(class_name=None):
                    keys = set()
                    try:
                        schema = load_database_structure()
                        if class_name and class_name != "<Any Type>":
                            config = schema.get(class_name, {})
                            keys.update(config.get("required", []))
                            keys.update(config.get("custom", []))
                        else:
                            for _name, config in schema_class_items(schema):
                                keys.update(config.get("required", []))
                                keys.update(config.get("custom", []))
                    except Exception:
                        pass
                    return sorted(list(keys))

                def update_db_display_keys():
                    db_display_keys = self.additional_keys.copy()
                    db_display_keys.extend(get_schema_keys(self.type_var.get()))
                    db_display_keys.insert(0, "<Any Property>")
                    db_display_keys.append("<Custom key...>")
                    return db_display_keys

                self.tree_display_names = ["<Any Tree>"]
                self.tree_display_map = {}
                for system_key, tree in self.search_sources:
                    file_name = os.path.basename(gui.multi_trees[system_key]['file'])
                    display_name = f"{file_name} ({system_key})"
                    self.tree_display_names.append(display_name)
                    self.tree_display_map[display_name] = system_key

                ttk.Label(frame, text="Target tree:").grid(row=0, column=0, sticky="w")
                self.target_tree_var = tk.StringVar(value="<Any Tree>")
                self.target_tree_cb = ttk.Combobox(frame, values=self.tree_display_names, textvariable=self.target_tree_var, state="readonly", width=28)
                self.target_tree_cb.grid(row=0, column=1, sticky="w")
                self.target_tree_cb.bind("<<ComboboxSelected>>", self.schedule_search)

                ttk.Label(frame, text="Node type:").grid(row=1, column=0, sticky="w")

                self.type_var = tk.StringVar(value='<Any Type>')
                self.type_cb = ttk.Combobox(frame, values=nodes_types, textvariable=self.type_var, state="readonly", width=28)
                self.type_cb.grid(row=1, column=1, sticky="w")

                ttk.Label(frame, text="Property key:").grid(row=2, column=0, sticky="w")
                self.key_var = tk.StringVar(value="<Any Property>")
                self.key_cb = ttk.Combobox(frame, values=update_db_display_keys(), textvariable=self.key_var, state="readonly", width=28)
                self.key_cb.grid(row=2, column=1, sticky="w")

                ttk.Label(frame, text="Search Value:").grid(row=3, column=0, sticky="w")

                val_frame = ttk.Frame(frame)
                val_frame.grid(row=3, column=1, sticky="w")
                self.val_var = tk.StringVar()
                self.val_entry = ttk.Entry(val_frame, textvariable=self.val_var, width=28)
                self.val_entry.pack(side="left")

                def clear_search():
                    self.val_var.set("")
                    self.schedule_search()
                    self.val_entry.focus()

                ttk.Button(val_frame, text="X", width=2, command=clear_search).pack(side="left", padx=2)

                self.partial_var = tk.BooleanVar(value=True)
                self.partial_cb = ttk.Checkbutton(frame, text="Search for partial matches", variable=self.partial_var, command=self.schedule_search)
                self.partial_cb.grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))

                self.status_var = tk.StringVar(value="Type to search...")
                ttk.Label(frame, textvariable=self.status_var, font=("TkDefaultFont", 9, "italic")).grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 4))

                def on_key_select(_event):
                    if self.key_var.get() == "<Custom key...>":
                        new_key = simpledialog.askstring("Custom key", "Enter custom property key:", parent=self)
                        if new_key:
                            self.key_var.set(new_key)
                            disp_keys = update_db_display_keys()
                            if new_key not in disp_keys:
                                disp_keys.insert(-1, new_key)
                                self.key_cb['values'] = disp_keys
                    elif _event.widget == self.type_cb:
                        self.key_cb['values'] = update_db_display_keys()
                        if self.key_cb.get() not in self.key_cb['values']:
                            self.key_var.set("<Any Property>")
                    self.schedule_search()

                self.type_cb.bind("<<ComboboxSelected>>", on_key_select)
                self.key_cb.bind("<<ComboboxSelected>>", on_key_select)
                self.val_entry.bind("<KeyRelease>", self.schedule_search)

                tree_frame = ttk.Frame(frame)
                tree_frame.grid(row=6, column=0, columnspan=2, sticky="nsew", pady=4)

                columns = ("Node ID", "Property", "Value", "File")
                self.results_tree = ttk.Treeview(tree_frame, columns=columns, show="headings", height=10)
                for col in columns:
                    self.results_tree.heading(col, text=col)
                self.results_tree.column("Node ID", width=120, anchor="w")
                self.results_tree.column("Property", width=120, anchor="w")
                self.results_tree.column("Value", width=250, anchor="w")
                self.results_tree.column("File", width=100, anchor="w")

                scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.results_tree.yview)
                self.results_tree.configure(yscroll=scrollbar.set)

                self.results_tree.pack(side="left", fill="both", expand=True)
                scrollbar.pack(side="right", fill="y")

                self.results_tree.bind("<Double-Button-1>", self.on_double_click_node)
                self.results_tree.bind("<Return>", self.on_enter_node)
                self.results_tree.bind("<<TreeviewSelect>>", self.on_select_node)

                def on_down_arrow(event):
                    if self.results_tree.get_children():
                        self.results_tree.focus_set()
                        first = self.results_tree.get_children()[0]
                        self.results_tree.selection_set(first)
                        self.results_tree.focus(first)
                        return "break"
                self.val_entry.bind("<Down>", on_down_arrow)

                ttk.Button(frame, text="Close", command=self.destroy).grid(row=7, column=0, columnspan=2, pady=4)

                frame.rowconfigure(6, weight=1)
                frame.columnconfigure(1, weight=1)

                self.after(100, self.val_entry.focus_set)

            def schedule_search(self, event=None):
                if event and event.keysym in ("Up", "Down", "Left", "Right", "Tab", "Return", "Shift_L", "Shift_R", "Control_L", "Control_R"):
                    return
                if self._search_after_id:
                    self.after_cancel(self._search_after_id)
                self._search_after_id = self.after(300, self.do_search)

            def _normalize_text(self, text, id_mode=False):
                import re
                normalized = str(text).lower()
                normalized = re.sub(r"[_-]+", " ", normalized)
                normalized = re.sub(r"\s+", " ", normalized).strip()
                if id_mode:
                    normalized = normalized.translate(str.maketrans({"b": "6", "6": "6", "e": "c", "c": "c"}))
                return normalized

            def _subsequence_match(self, query, target):
                query = query.replace(" ", "")
                target = target.replace(" ", "")
                if not query:
                    return True
                target_iter = iter(target)
                return all(ch in target_iter for ch in query)

            def _text_matches(self, query, target, mode, id_mode=False):
                if mode == "exact":
                    return self._normalize_text(query, id_mode) == self._normalize_text(target, id_mode)

                query_norm = self._normalize_text(query, id_mode)
                target_norm = self._normalize_text(target, id_mode)
                if query_norm in target_norm:
                    return True

                if mode == "subsequence":
                    return self._subsequence_match(query_norm, target_norm)

                return False

            def _matches_node(self, node, key_query, value_query, mode):
                obj = node.data.get("obj")
                if not obj:
                    return False, None, None

                props_raw = getattr(obj, "properties", {})
                if not isinstance(props_raw, dict):
                    return False, None, None

                props = dict(props_raw)
                props.update({attr_key: getattr(obj, attr_key, "") for attr_key in self.additional_keys if hasattr(obj, attr_key)})

                any_key = (key_query == "<Any Property>")

                for prop_key, prop_value in props.items():
                    prop_key_text = str(prop_key)
                    prop_value_text = "" if prop_value is None else str(prop_value)
                    id_mode = prop_key_text.lower() == "id"

                    if any_key:
                        key_ok = True
                    elif mode == "exact":
                        key_ok = self._text_matches(key_query, prop_key_text, "exact", id_mode=False)
                    else:
                        key_ok = self._text_matches(key_query, prop_key_text, mode, id_mode=False)

                    if mode == "exact":
                        value_ok = True if value_query == "" else self._text_matches(value_query, prop_value_text, "exact", id_mode=id_mode)
                    else:
                        value_ok = True if value_query == "" else self._text_matches(value_query, prop_value_text, mode, id_mode=id_mode)

                    if key_ok and value_ok:
                        return True, prop_key_text, prop_value_text

                return False, None, None

            def _collect_matches(self, mode):
                matches = []
                seen_nodes = set()
                key_query = self.key_var.get().strip()
                value_query = self.val_var.get().strip()

                if not value_query and key_query == "<Any Property>":
                    return matches

                selected_tree = self.target_tree_var.get()
                target_sys_key = self.tree_display_map.get(selected_tree)

                for system_key, tree in self.search_sources:
                    if target_sys_key and system_key != target_sys_key:
                        continue
                    if not tree:
                        continue
                    for node in tree.all_nodes_itr():
                        if node.tag == "SYSTEM":
                            continue
                        if self.type_var.get() != "<Any Type>" and node.tag != self.type_var.get():
                            continue

                        matched, prop_key, prop_value = self._matches_node(node, key_query, value_query, mode)
                        node_token = (system_key, node.identifier)
                        if matched and node_token not in seen_nodes:
                            matches.append((
                                system_key,
                                node.identifier,
                                node.tag,
                                getattr(node.data.get("obj"), "id", node.identifier),
                                prop_key,
                                prop_value,
                            ))
                            seen_nodes.add(node_token)

                return matches

            def do_search(self):
                self.status_var.set("Searching...")
                self.result_entries = []
                self.search_complete = False
                self.timeout_shown = False

                def check_timeout():
                    if self.search_complete:
                        return
                    if not self.timeout_shown:
                        self.timeout_shown = True
                        messagebox.showwarning("Search Timeout", "Search is taking longer than expected (10+ seconds)...", parent=self)
                    if not self.search_complete:
                        self.after(10000, check_timeout)

                def search_thread():
                    try:
                        if not self.search_sources:
                            self.after_idle(lambda: update_results([]))
                            return

                        key = self.key_var.get().strip()
                        val = self.val_var.get().strip()
                        if not val and key == "<Any Property>":
                            self.after_idle(lambda: update_results([]))
                            return

                        if not self.partial_var.get():
                            matches = self._collect_matches("exact")
                        else:
                            exact_matches = self._collect_matches("exact")
                            seen_nodes = {(s, n) for s, n, *_ in exact_matches}
                            normalized_matches = self._collect_matches("substring")
                            matches = exact_matches[:]
                            for item in normalized_matches:
                                if (item[0], item[1]) not in seen_nodes:
                                    matches.append(item)
                                    seen_nodes.add((item[0], item[1]))

                            if not matches:
                                matches = self._collect_matches("subsequence")

                        self.after_idle(lambda: update_results(matches))
                    except Exception as e:
                        self.after_idle(lambda: update_results([]))
                        self.after_idle(lambda: messagebox.showerror("Error", f"Search error: {e}", parent=self))

                def update_results(matches):
                    self.search_complete = True
                    self.result_entries = [
                        {"system_key": system_key, "node_id": node_id}
                        for system_key, node_id, *_rest in matches
                    ]

                    self.results_tree.delete(*self.results_tree.get_children())
                    for system_key, node_id, node_tag, node_id_text, prop_key, prop_value in matches:
                        file_name = os.path.basename(gui.multi_trees[system_key]['file'])
                        self.results_tree.insert("", "end", values=(
                            f"{node_tag} [{node_id_text}]",
                            prop_key,
                            prop_value,
                            file_name
                        ))

                    if not self.result_entries:
                        self.status_var.set("No matches found.")
                    else:
                        self.status_var.set(f"Found {len(self.result_entries)} matches.")

                self.after(10000, check_timeout)
                threading.Thread(target=search_thread, daemon=True).start()

            def on_select_node(self, _event):
                sel = self.results_tree.selection()
                if not sel:
                    return
                idx = self.results_tree.index(sel[0])
                if idx >= len(self.result_entries):
                    return
                entry = self.result_entries[idx]
                self.open_and_focus_node(entry["system_key"], entry["node_id"])

            def on_double_click_node(self, _event):
                sel = self.results_tree.selection()
                if not sel:
                    return
                idx = self.results_tree.index(sel[0])
                if idx >= len(self.result_entries):
                    return
                entry = self.result_entries[idx]
                self.open_and_focus_node(entry["system_key"], entry["node_id"])
                self.destroy()
                gui.edit_node()

            def on_enter_node(self, _event):
                self.on_double_click_node(_event)

            def open_and_focus_node(self, system_key, node_id):
                gui.select_node_by_id(node_id, system_key)



        if not self.multi_trees:
            messagebox.showwarning("No Tree", "No tree loaded.")
            return
        SearchWindow(self.root, self.treeview)

# ---------- Main Launch ----------
def show_callback_exception(exc_type, exc_value, exc_traceback):
    details = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    dlg = tk.Toplevel()
    dlg.title("Unexpected Error")
    dlg.geometry("760x420")
    dlg.minsize(520, 260)
    dlg.transient(dlg.master)

    frame = ttk.Frame(dlg)
    frame.pack(fill="both", expand=True, padx=10, pady=10)

    ttk.Label(
        frame,
        text="An unexpected error occurred. Details:",
        font=("TkDefaultFont", 10, "bold")
    ).pack(anchor="w", pady=(0, 6))

    text_frame = ttk.Frame(frame)
    text_frame.pack(fill="both", expand=True)

    text = tk.Text(text_frame, wrap="word", height=14)
    text.insert("1.0", details)
    text.configure(state="disabled")
    text.pack(side="left", fill="both", expand=True)

    scroll = ttk.Scrollbar(text_frame, orient="vertical", command=text.yview)
    scroll.pack(side="right", fill="y")
    text.configure(yscrollcommand=scroll.set)

    ttk.Button(frame, text="Close", command=dlg.destroy).pack(anchor="e", pady=(8, 0))
    dlg.grab_set()
    dlg.focus_set()


def launch_gui(project=None, hexcode=None, new_child_proposal=None):
    if project is None or hexcode is None:
        try:
            import argparse
            parser = argparse.ArgumentParser(description="Sample Database Explorer", add_help=False)
            parser.add_argument("-p", "--project", type=str, default=None, help="Database project name to activate")
            parser.add_argument("-s", "--hexcode", "--sample", type=str, default=None, help="Sample hex node ID to select")
            parsed_args, _ = parser.parse_known_args()
            if project is None:
                project = parsed_args.project
            if hexcode is None:
                hexcode = parsed_args.hexcode
        except Exception:
            pass

    root = tk.Tk()
    root.report_callback_exception = show_callback_exception
    icon_path = get_app_icon_path()
    try:
        root.iconbitmap(icon_path)
        root.iconbitmap(default=icon_path)
    except Exception:
        pass
    try:
        root.iconphoto(True, tk.PhotoImage(file=icon_path))
    except Exception:
        pass
    root.geometry("1280x820")
    # action = show_discover_properties_window(root)
    # if action == "discover":
    #     discover_required_properties()
    _app = SampleTreeGUI(root, initial_project=project, initial_hexcode=hexcode,
                         new_child_proposal=new_child_proposal)
    root.mainloop()


if __name__ == "__main__":
    launch_gui()

